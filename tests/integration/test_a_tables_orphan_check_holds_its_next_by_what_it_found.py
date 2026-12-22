"""Maintenance looks for files under a table that no version uses, and what it finds decides when it looks again.

It waits a day while files are left to decide on. Each check that leaves none doubles the wait, up to
`MAINTENANCE_ORPHAN_CHECK_CEILING_DAYS`. A table it cannot or may not check waits that long at once, one that is gone is
checked no more, and a read that fails raises, so that the worker tries again.
"""

import logging
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import quote

import boto3
import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
from botocore.exceptions import ClientError
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, DescribeTableRequest, RegisterTableRequest
from psycopg import sql
from pydantic import BaseModel, SecretStr

from catalog.services.warehouses import ensure_catalog_row
from lakehouse.database import SCHEMA, Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair, StoreCredentialUnavailableError
from lakehouse.storage.errors import StorageError, store_call
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import orphan_check, orphans
from maintenance.services.orphan_check import OrphanCheckIncompleteError
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.tasks import run_task
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, maintain_tier_door
from tests.postgres_server import ROLES, PostgresDatabase


TABLE = "lance_catalog$db$events"
#: The table's key. Its `%` is escaped in the table's location and not in the store's listing.
LOCATION = "c0ffee00_db$events 100%"
DAY = timedelta(days=1)
#: The retention every table here is kept under (`MAINTENANCE_OLDER_THAN_DAYS`).
RETENTION = timedelta(days=3)


def _s3(moto_url: str) -> Any:  # noqa: ANN401 — boto3's client is untyped
    return boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")


@pytest.fixture
def bucket(moto_url: str) -> str:
    """A bucket of this test's own, since every moto server in the process shares one store."""
    name = f"lake-{uuid.uuid4().hex[:8]}"
    _s3(moto_url).create_bucket(Bucket=name)
    return name


@pytest.fixture
def store(moto_url: str) -> StorageOptions:
    return lance_storage_options(moto_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")


@pytest.fixture
def settings(moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., MaintenanceSettings]]:
    """Call it with environment variables to get the service's settings read with them set."""
    base = {
        "MAINTENANCE_S3_ENDPOINT": moto_url,
        "MAINTENANCE_S3_ACCESS_KEY_ID": "test",
        "MAINTENANCE_S3_SECRET_ACCESS_KEY": "test",
        "MAINTENANCE_S3_BUCKET": bucket,
        "MAINTENANCE_CATALOG_URL": CATALOG_URL,
        "MAINTENANCE_OLDER_THAN_DAYS": str(RETENTION.days),
        "MAINTENANCE_ORPHAN_CHECK_CEILING_DAYS": "30",
    }
    from maintenance.core.config import get_settings

    def _settings(**env: str) -> MaintenanceSettings:
        for key, value in {**base, **env}.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return get_settings()

    yield _settings
    get_settings.cache_clear()


class _Held(BaseModel):
    """A task the queue was asked to hold until `at`."""

    task: Task
    at: datetime


class _Queue:
    """Stands in for `TaskQueue` and keeps, in order, what it is asked to hold."""

    def __init__(self) -> None:
        self.held: list[_Held] = []

    async def schedule_at(self, task: Task, at: datetime) -> None:
        self.held.append(_Held(task=task, at=at))

    async def follow_up(self, task: Task, at: datetime) -> bool:
        self.held.append(_Held(task=task, at=at))
        return True

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        self.held.append(_Held(task=task, at=at))
        return True


def _rows(n: int) -> pa.Table:
    return pa.table({"id": pa.array(range(n), pa.int64())})


def _table(  # noqa: PLR0913 — the table's place and what holds it
    *, database_url: str, bucket: str, options: StorageOptions, registered: bool = True, uuid_: str | None = None, warehouse: str = "lance_catalog"
) -> Task:
    """Write a table of one version in `bucket` and its row, register it if asked, and return the check's task for it."""
    root = f"s3://{bucket}"
    segments = [warehouse, "db", "events"]
    described = f"{root}/{quote(LOCATION)}"
    lance.write_dataset(_rows(3), described, storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    namespace = connect("dir", {"root": root, **{f"storage.{key}": value for key, value in options.in_clear().items()}})
    ensure_catalog_row(namespace, warehouse)
    namespace.create_namespace(CreateNamespaceRequest(id=segments[:2], properties={UUID_PROPERTY: str(uuid.uuid4())}))
    if registered:
        namespace.register_table(RegisterTableRequest(id=segments, location=LOCATION))
        described = str(namespace.describe_table(DescribeTableRequest(id=segments)).location)
    table_uuid = str(uuid.uuid4())
    seeding.put_table(database_url, table_uuid, name="$".join(segments), location=described, laid_out=not registered)
    return Task(kind="orphans", uuid=uuid_ or table_uuid, location=described)


def _plant(moto_url: str, bucket: str, rel: str) -> float:
    """Put a file no version uses under the table, as a failed commit does. Returns the second the store lists it at."""
    _s3(moto_url).put_object(Bucket=bucket, Key=f"{LOCATION}/{rel}", Body=b"x" * 64)
    return float(int(time.time()))


def _a_second_after(listed: float) -> None:
    """Wait until the second `listed` is over.

    The store lists times in whole seconds, and the check skips a file that may be newer than its own start.
    """
    deadline = time.monotonic() + 3
    while time.time() < listed + 1.05:
        assert time.monotonic() < deadline, "the clock did not move"


def _check(task: Task, settings: MaintenanceSettings, *, database: Database, vend_refused: bool = False) -> _Queue:
    """Run `task`. With `vend_refused` the catalog gives maintenance no credential for the table."""
    import asyncio

    queue = _Queue()
    with maintain_tier_door(lambda _table: task.location) as router:
        if vend_refused:
            router["vend"].mock(return_value=httpx.Response(403, json={"code": 13, "detail": "not yours"}))
        asyncio.run(run_task(task, settings=settings, queue=cast(TaskQueue, queue), emitter=NoopEmitter(), control=NoopControlEmitter(), database=database))
    return queue


def _next(queue: _Queue, task: Task, started: datetime) -> tuple[int, timedelta] | None:
    """The interval of the next check of `task` and how far out it is, to the minute, or `None` when none is held."""
    held = [entry for entry in queue.held if entry.task.kind == "orphans" and entry.task.uuid == task.uuid]
    if not held:
        return None
    (entry,) = held
    return entry.task.interval_hours, timedelta(minutes=round((entry.at - started).total_seconds() / 60))


def _clean(**_: Any) -> None:
    return None


def _a_data_file(*, moto_url: str, bucket: str, **_: Any) -> None:
    _a_second_after(_plant(moto_url, bucket, f"data/{uuid.uuid4().hex}.lance"))


def _a_branch(*, task: Task, options: StorageOptions, **_: Any) -> None:
    lance.dataset(task.location, storage_options=options.in_clear()).create_branch("feature-a")


def _too_many_files(*, monkeypatch: pytest.MonkeyPatch, **_: Any) -> None:
    monkeypatch.setattr(orphans, "_MAX_REFERENCED_FILES", 1)


def _too_many_listed(*, moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch, **_: Any) -> None:
    """More unused files under the table than one check lists, as a writer that keeps failing leaves."""
    monkeypatch.setattr(orphans, "_MAX_LISTED_FILES", len(_s3(moto_url).list_objects_v2(Bucket=bucket, Prefix=f"{LOCATION}/")["Contents"]))
    _a_data_file(moto_url=moto_url, bucket=bucket)


def _in_the_trash(*, task: Task, database_url: str, **_: Any) -> None:
    seeding.put_trash(database_url, task.uuid, name=TABLE, location=task.location)


@pytest.mark.parametrize(
    ("ran_at", "shape", "registered", "another_uuid", "next_check"),
    [
        pytest.param(24, _clean, True, False, (48, 2 * DAY), id="a-clean-table-doubles-its-interval"),
        pytest.param(24 * 20, _clean, True, False, (24 * 30, 30 * DAY), id="a-clean-table-at-the-ceiling-stays-there"),
        pytest.param(24, _a_data_file, True, False, (48, 2 * DAY), id="files-lance-reclaims-itself-double-it-too"),
        pytest.param(24, _a_branch, True, False, (24 * 30, 30 * DAY), id="a-table-with-a-branch-is-excluded-to-the-ceiling"),
        pytest.param(24, _too_many_files, True, False, (24 * 30, 30 * DAY), id="a-table-past-the-file-ceiling-is-excluded-to-the-ceiling"),
        pytest.param(24, _too_many_listed, True, False, (24 * 30, 30 * DAY), id="a-table-past-the-listing-ceiling-is-excluded-to-the-ceiling"),
        pytest.param(24 * 4, _clean, False, False, (24, DAY), id="a-table-no-manifest-row-names-is-held-at-the-floor"),
        pytest.param(24, _in_the_trash, True, False, None, id="a-table-in-the-trash-is-checked-no-more"),
        pytest.param(24, _clean, True, True, None, id="a-table-gone-from-its-location-is-checked-no-more"),
    ],
)
def test_a_check_holds_the_next_by_what_it_found(
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    ran_at: int,
    shape: Callable[..., None],
    registered: bool,
    another_uuid: bool,
    next_check: tuple[int, timedelta] | None,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store, registered=registered, uuid_=str(uuid.uuid4()) if another_uuid else None)
    task = task.model_copy(update={"interval_hours": ran_at})
    shape(task=task, moto_url=moto_url, bucket=bucket, options=store, monkeypatch=monkeypatch, database_url=catalog_database.url)
    started = datetime.now(UTC)

    queue = _check(task, settings(), database=maintenance_database)

    assert _next(queue, task, started) == next_check


def _in_a_bucket_nothing_configures(*, database_url: str, moto_url: str, bucket: str, store: StorageOptions) -> Task:
    elsewhere = f"{bucket}-elsewhere"
    _s3(moto_url).create_bucket(Bucket=elsewhere)
    return _table(database_url=database_url, bucket=elsewhere, options=store)


def _in_a_deactivated_warehouse_in_a_configured_bucket(*, database_url: str, bucket: str, store: StorageOptions, **_: Any) -> Task:
    """A table in a deactivated warehouse, whose bucket is also the one `MAINTENANCE_S3_BUCKET` names."""
    seeding.put_warehouse(database_url, {"id": "wh-gone", "bucket": bucket, "root_uri": f"s3://{bucket}", "project": "acme", "status": "deactivated"})
    return _table(database_url=database_url, bucket=bucket, options=store, warehouse="wh-gone")


def _under_a_first_segment_naming_no_warehouse(*, database_url: str, bucket: str, store: StorageOptions, **_: Any) -> Task:
    """A table whose name begins with an id that no warehouse has."""
    return _table(database_url=database_url, bucket=bucket, options=store, warehouse="wh-nowhere")


@pytest.mark.parametrize(
    "placed",
    [
        pytest.param(_in_a_bucket_nothing_configures, id="estate-warehouse-in-a-bucket-nothing-configures"),
        pytest.param(_in_a_deactivated_warehouse_in_a_configured_bucket, id="a-deactivated-warehouse-in-a-configured-bucket"),
        pytest.param(_under_a_first_segment_naming_no_warehouse, id="a-first-segment-naming-no-warehouse"),
    ],
)
def test_a_table_in_a_bucket_maintenance_does_not_govern_is_checked_at_the_ceiling(
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    placed: Callable[..., Task],
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """A registered warehouse's own status decides whether its tables are maintained. The configured buckets decide only
    for the deployment's own warehouse."""
    task = placed(moto_url=moto_url, bucket=bucket, store=store, database_url=catalog_database.url)
    started = datetime.now(UTC)

    assert _next(_check(task, settings(), database=maintenance_database), task, started) == (24 * 30, 30 * DAY)


def _its_manifests_unreadable(*, moto_url: str, bucket: str, store: StorageOptions, database_url: str) -> Task:
    task = _table(database_url=database_url, bucket=bucket, options=store)
    s3 = _s3(moto_url)
    for entry in s3.list_objects_v2(Bucket=bucket, Prefix=f"{LOCATION}/_versions/")["Contents"]:
        s3.put_object(Bucket=bucket, Key=entry["Key"], Body=b"not a manifest")
    return task


def _its_warehouses_row_unreadable(*, moto_url: str, bucket: str, store: StorageOptions, database_url: str) -> Task:
    """A table in a warehouse whose row the database no longer lets maintenance read."""
    del moto_url
    seeding.put_warehouse(database_url, {"id": "wh-refused", "bucket": bucket, "project": "acme"})
    with psycopg.connect(database_url, autocommit=True) as owner:
        owner.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sql.Identifier(SCHEMA, "warehouses"), sql.Identifier(ROLES.maintenance)))
    return _table(database_url=database_url, bucket=bucket, options=store, warehouse="wh-refused")


def _its_row_unreadable(*, moto_url: str, bucket: str, store: StorageOptions, database_url: str) -> Task:
    """A table whose row the database no longer lets maintenance read."""
    del moto_url
    task = _table(database_url=database_url, bucket=bucket, options=store)
    with psycopg.connect(database_url, autocommit=True) as owner:
        owner.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sql.Identifier(SCHEMA, "governed_objects"), sql.Identifier(ROLES.maintenance)))
    return task


@pytest.mark.parametrize(
    ("placed", "unread"),
    [
        pytest.param(_its_row_unreadable, r"^the table's row could not be read", id="its-row"),
        pytest.param(_its_manifests_unreadable, r"^ValueError: Encountered corrupt file .*manifest is only 14 bytes", id="its-manifests"),
        pytest.param(_its_warehouses_row_unreadable, r"^the table's warehouse could not be read$", id="its-warehouses-row"),
    ],
)
def test_a_check_whose_table_cannot_be_read_is_tried_again(  # noqa: PLR0913 — one case's store and what the check must say
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    placed: Callable[..., Task],
    unread: str,
    caplog: pytest.LogCaptureFixture,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
) -> None:
    """The check raises and holds no next one, so the worker gets the task again. An alert counts incomplete checks."""
    task = placed(moto_url=moto_url, bucket=bucket, store=store, database_url=postgres_database.url)

    with caplog.at_level(logging.WARNING, logger="maintenance.services.orphan_check"), pytest.raises(OrphanCheckIncompleteError, match=unread):
        _check(task, settings(), database=maintenance_database)

    assert _outcomes(caplog) == ["incomplete"]


def _outcomes(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The outcome of each check the worker logged."""
    return [record.__dict__["outcome"] for record in caplog.records if record.getMessage() == "maintenance_orphan_check"]


def _refused(status: int) -> StorageError:
    """What reading the table's files raises when the store answers `status`."""
    answer: Any = {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": status}}
    try:
        with store_call("opening the table's objects"):
            raise ClientError(answer, "GetObject")
    except StorageError as mapped:
        return mapped
    raise AssertionError("the store seam mapped nothing")


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_refused(503), id="the-store-answers-503-to-the-tables-objects"),
        pytest.param(StoreCredentialUnavailableError("the store session has lapsed"), id="the-pods-store-session-has-lapsed"),
    ],
)
def test_a_check_the_store_does_not_answer_is_an_incomplete_check(  # noqa: PLR0913 — one case's store and what the check must say
    *,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """A store that refuses the read, or a store session that has expired, says nothing about the table."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)

    def unanswered(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(orphan_check, "fs_and_base", unanswered)

    with caplog.at_level(logging.WARNING, logger="maintenance.services.orphan_check"), pytest.raises(OrphanCheckIncompleteError):
        _check(task, settings(), database=maintenance_database)

    assert _outcomes(caplog) == ["incomplete"]


#: How long an unused file is kept here. The old file is two seconds past it, since the store lists whole seconds. The
#: young one is checked about a second after it is written, which leaves a slow host six seconds to list it.
GRACE_SECONDS = 8


def _until(at: float) -> None:
    """Wait until the clock reaches `at`."""
    deadline = time.monotonic() + max(at - time.time(), 0) + 3
    while time.time() < at:
        assert time.monotonic() < deadline, "the clock did not move"
        time.sleep(0.05)


@pytest.mark.parametrize(
    ("young", "policy", "vend_refused", "deleted", "outcome", "next_check"),
    [
        pytest.param(False, None, False, True, "reclaimed", (48, 2 * DAY), id="every-aged-file-is-deleted-and-the-interval-doubles"),
        pytest.param(True, None, False, True, "stranded", (24, DAY), id="a-file-within-its-grace-is-kept-and-holds-the-floor"),
        pytest.param(False, {"cleanup_enabled": False}, False, False, "stranded", (24, DAY), id="a-table-kept-whole-is-deleted-nothing"),
        pytest.param(False, None, True, False, "stranded", (24, DAY), id="a-vend-the-catalog-refuses-deletes-nothing"),
    ],
)
def test_a_stranded_file_past_its_grace_is_deleted(  # noqa: PLR0913 — one case's store and what the check must leave
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    caplog: pytest.LogCaptureFixture,
    young: bool,
    policy: dict[str, object] | None,
    vend_refused: bool,
    deleted: bool,
    outcome: str,
    next_check: tuple[int, timedelta],
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """A commit that lost a race leaves its transaction and deletion files where Lance's cleanup never lists them, so the
    check must delete them. It deletes nothing when the table's policy keeps all history or the catalog gives it no
    credential."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store).model_copy(update={"interval_hours": 24})
    if policy is not None:
        seeding.put_policy(postgres_database.url, {"kind": "table", "id": TABLE, "uuid": task.uuid, **policy})
    aged = [f"_transactions/9-{uuid.uuid4()}.txn", f"_deletions/0-9-{uuid.uuid4().hex[:16]}.arrow"]
    planted = max(_plant(moto_url, bucket, rel) for rel in aged)
    _until(planted + GRACE_SECONDS + 2)
    kept = [f"_transactions/9-{uuid.uuid4()}.txn"] if young else []
    for rel in kept:
        planted = _plant(moto_url, bucket, rel)
    _a_second_after(planted)
    started = datetime.now(UTC)

    with caplog.at_level(logging.INFO, logger="maintenance.services.orphan_check"):
        queue = _check(task, settings(MAINTENANCE_UNREFERENCED_GRACE_SECONDS=str(GRACE_SECONDS)), database=maintenance_database, vend_refused=vend_refused)

    listed = {entry["Key"] for entry in _s3(moto_url).list_objects_v2(Bucket=bucket, Prefix=f"{LOCATION}/").get("Contents", [])}
    left = [rel for rel in [*aged, *kept] if f"{LOCATION}/{rel}" in listed]
    checked = [record.__dict__ for record in caplog.records if record.getMessage() == "maintenance_orphan_check"]
    assert (left, [(entry["outcome"], entry["removed"], entry["withheld"]) for entry in checked]) == (
        kept if deleted else [*aged, *kept],
        [(outcome, len(aged) if deleted else 0, len(aged) if vend_refused else 0)],
    )
    assert _next(queue, task, started) == next_check


def test_a_file_written_while_the_check_reads_is_no_finding(
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """A commit that lands during the check writes files the check did not see any version use. Only their age tells them
    from unused ones."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    read = orphans.referenced_paths_of

    def _a_commit_lands(ds: lance.LanceDataset, uri: str) -> tuple[set[str], int]:
        found = read(ds, uri)
        _plant(moto_url, bucket, f"_transactions/9-{uuid.uuid4()}.txn")
        return found

    monkeypatch.setattr(orphans, "referenced_paths_of", _a_commit_lands)
    started = datetime.now(UTC)

    assert _next(_check(task, settings(), database=maintenance_database), task, started) == (48, 2 * DAY)


def test_a_tables_pass_holds_its_first_check_a_day_out(
    *, bucket: str, store: StorageOptions, settings: Callable[..., MaintenanceSettings], maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """The first maintenance pass of a table starts its checks. A later one replaces no check that is already held."""
    check = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    started = datetime.now(UTC)

    queue = _check(check.model_copy(update={"kind": "table"}), settings(), database=maintenance_database)

    assert _next(queue, check, started) == (24, DAY)
