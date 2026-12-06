"""Each table's orphan check is a task of its own, and holds its next check by what it found (owner, 2026-11-09/10).

Driven through the worker's own `run_task` for an `orphans` task, over a moto store, for a table registered in a real
`dir` namespace's `__manifest`, its location held by the table's row under its uuid as a catalog door holds it. What the bus does with
a schedule is the bus lane's claim; here the queue records what the check asks of it, with `TaskQueue`'s signatures.

The interval rule: the floor F is a day and the ceiling C `MAINTENANCE_ORPHAN_CHECK_CEILING_DAYS`. Stranded or
undecided files hold the next check at F; a raised floor at max(F, the table's retention + a day), since the floor moves
only once a pass cleans the manifests beneath the raise; a clean check, or one finding only files Lance reclaims itself,
doubles the interval it ran at up to C; an excluded table (a branch, too many files) waits C, and so does a table in a
bucket maintenance does not govern; a table whose policy record is no policy waits F; a table gone or in the trash is
checked no more; a read that fails raises, so the worker tries again.

A file the store lists to the whole second is placed anywhere in that second, so a planted file is a finding only once
the check starts in a later second (`_a_second_after`): a polled clock, not a sleep.
"""

import logging
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import boto3
import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, DescribeTableRequest, RegisterTableRequest
from psycopg import sql
from pydantic import BaseModel, SecretStr

from catalog.services.warehouses import ensure_catalog_row
from lakehouse.database import SCHEMA, Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.lancekit.listing_floor import FLOOR_KEY
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import record_store
from lakehouse.storage.credential import S3KeyPair, StoreCredentialUnavailableError
from lakehouse.storage.errors import StorageError, store_call
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import orphan_check, orphans
from maintenance.services.floor import raise_listing_floor
from maintenance.services.orphan_check import OrphanCheckIncompleteError
from maintenance.services.orphans import OrphanFile
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.tasks import run_task
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, maintain_tier_door
from tests.integration.store_requests import StoreRequest, counted
from tests.postgres_server import ROLES, PostgresDatabase


TABLE = "lance_catalog$db$events"
LOCATION = "c0ffee00_db$events"
DAY = timedelta(days=1)
#: The retention every table here is kept under (`MAINTENANCE_OLDER_THAN_DAYS`).
RETENTION = timedelta(days=3)


def _s3(moto_url: str) -> Any:  # noqa: ANN401 — boto3's client is untyped
    return boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")


@pytest.fixture
def bucket(moto_url: str) -> str:
    """A bucket of this test's own: moto's in-process backend is shared by every server in the process."""
    name = f"lake-{uuid.uuid4().hex[:8]}"
    _s3(moto_url).create_bucket(Bucket=name)
    return name


@pytest.fixture
def store(moto_url: str) -> StorageOptions:
    return lance_storage_options(moto_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")


@pytest.fixture
def catalog(moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real catalog over this test's bucket, whose maintainer doors answer the check's floor raise ([[LH-575]]): the
    table a test registers there and claims under its uuid is the table the door resolves."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()


@pytest.fixture
def settings(moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., MaintenanceSettings]]:
    """``settings(**env)``: the service's settings as the environment gives them, with ``env`` set on top."""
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
    """What a check asked the queue for: a task held until ``at``, as a schedule or as a follow-up."""

    task: Task
    at: datetime
    follow_up: bool = False


class _Queue:
    """The queue as the check uses it, with `TaskQueue`'s signatures: what it is asked to hold, kept in order."""

    def __init__(self) -> None:
        self.held: list[_Held] = []

    async def schedule_at(self, task: Task, at: datetime) -> None:
        self.held.append(_Held(task=task, at=at))

    async def follow_up(self, task: Task, at: datetime) -> bool:
        self.held.append(_Held(task=task, at=at, follow_up=True))
        return True

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        self.held.append(_Held(task=task, at=at))
        return True


def _rows(n: int) -> pa.Table:
    return pa.table({"id": pa.array(range(n), pa.int64())})


def _table(  # noqa: PLR0913 — the table's place and what holds it
    *, database_url: str, bucket: str, options: StorageOptions, registered: bool = True, uuid_: str | None = None, warehouse: str = "lance_catalog"
) -> Task:
    """A table of one version in ``bucket``, registered (or not) in its ``__manifest`` as ``<warehouse>$db$events`` under
    the warehouse's own row (a catalog on the bucket made it already, or this does), its location held by a table row
    under a fresh uuid; the check's task for it."""
    root = f"s3://{bucket}"
    segments = [warehouse, "db", "events"]
    lance.write_dataset(_rows(3), f"{root}/{LOCATION}", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    namespace = connect("dir", {"root": root, **{f"storage.{key}": value for key, value in options.in_clear().items()}})
    ensure_catalog_row(namespace, warehouse)
    namespace.create_namespace(CreateNamespaceRequest(id=segments[:2], properties={UUID_PROPERTY: str(uuid.uuid4())}))
    described = f"{root}/{LOCATION}"
    if registered:
        namespace.register_table(RegisterTableRequest(id=segments, location=LOCATION))
        described = str(namespace.describe_table(DescribeTableRequest(id=segments)).location)
    table_uuid = str(uuid.uuid4())
    seeding.put_table(database_url, table_uuid, name="$".join(segments), location=described, laid_out=not registered)
    return Task(kind="orphans", uuid=uuid_ or table_uuid, location=described)


def _plant(moto_url: str, bucket: str, rel: str) -> float:
    """An unreferenced file under the table, as an aborted commit leaves one; the second the store lists it at."""
    _s3(moto_url).put_object(Bucket=bucket, Key=f"{LOCATION}/{rel}", Body=b"x" * 64)
    return float(int(time.time()))


def _a_second_after(listed: float) -> None:
    """Wait, against a deadline, until the clock has left the second ``listed`` names, so the check's cut lies past it."""
    deadline = time.monotonic() + 3
    while time.time() < listed + 1.05:
        assert time.monotonic() < deadline, "the clock did not move"


def _check(task: Task, settings: MaintenanceSettings, *, database: Database, catalog: TestClient | None = None) -> _Queue:
    """Run ``task`` reading its policy through ``database``, its vends answered over the table's location, and with
    ``catalog`` its maintainer doors by that app."""
    import asyncio

    queue = _Queue()
    with maintain_tier_door(lambda _table: task.location, catalog=catalog):
        asyncio.run(run_task(task, settings=settings, queue=cast(TaskQueue, queue), emitter=NoopEmitter(), control=NoopControlEmitter(), database=database))
    return queue


def _next(queue: _Queue, task: Task, started: datetime) -> tuple[int, timedelta] | None:
    """The interval the next check of ``task`` is held at, and how far out, rounded to the minute; None when none is."""
    held = [entry for entry in queue.held if entry.task.kind == "orphans" and entry.task.uuid == task.uuid]
    if not held:
        return None
    (entry,) = held
    return entry.task.interval_hours, timedelta(minutes=round((entry.at - started).total_seconds() / 60))


def _clean(**_: Any) -> None:
    return None


def _a_data_file(*, moto_url: str, bucket: str, **_: Any) -> None:
    _a_second_after(_plant(moto_url, bucket, f"data/{uuid.uuid4().hex}.lance"))


def _a_transaction_file(*, moto_url: str, bucket: str, **_: Any) -> None:
    _a_second_after(_plant(moto_url, bucket, f"_transactions/9-{uuid.uuid4()}.txn"))


def _a_branch(*, task: Task, options: StorageOptions, **_: Any) -> None:
    lance.dataset(task.location, storage_options=options.in_clear()).create_branch("feature-a")


def _too_many_files(*, monkeypatch: pytest.MonkeyPatch, **_: Any) -> None:
    monkeypatch.setattr(orphans, "_MAX_REFERENCED_FILES", 1)


def _too_many_listed(*, moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch, **_: Any) -> None:
    """More files under the table than one check lists, none of them referenced: what a writer leaves that keeps
    failing before its commit."""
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
        pytest.param(24 * 8, _a_transaction_file, True, False, (24, DAY), id="a-stranded-file-holds-it-at-the-floor"),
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
    version = lance.dataset(task.location, storage_options=store.in_clear()).version
    started = datetime.now(UTC)

    queue = _check(task, settings(), database=maintenance_database)

    assert _next(queue, task, started) == next_check
    assert [entry for entry in queue.held if entry.follow_up] == [], "a check that raised no floor held a pass"
    assert lance.dataset(task.location, storage_options=store.in_clear()).version == version, "a check that raised no floor wrote a version"


def _in_a_bucket_nothing_configures(*, database_url: str, moto_url: str, bucket: str, store: StorageOptions) -> Task:
    elsewhere = f"{bucket}-elsewhere"
    _s3(moto_url).create_bucket(Bucket=elsewhere)
    return _table(database_url=database_url, bucket=elsewhere, options=store)


def _in_a_deactivated_warehouse_in_a_configured_bucket(*, database_url: str, bucket: str, store: StorageOptions, **_: Any) -> Task:
    """The table is in a warehouse offboarding has deactivated, whose bucket is also the one this deployment configures
    (`MAINTENANCE_S3_BUCKET`): the warehouse's status is what decides, not the configured list."""
    record_store.put_record(
        f"s3://{bucket}",
        store,
        "_warehouses/wh-gone.json",
        record={"id": "wh-gone", "bucket": bucket, "root_uri": f"s3://{bucket}", "project": "acme", "status": "deactivated"},
    )
    return _table(database_url=database_url, bucket=bucket, options=store, warehouse="wh-gone")


def _under_a_first_segment_naming_no_warehouse(*, database_url: str, bucket: str, store: StorageOptions, **_: Any) -> Task:
    """The table's name begins with an id no warehouse record holds and that is not the estate's own: no warehouse the
    catalog serves, whatever bucket it is in."""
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
    """A deactivated warehouse's table, one outside every bucket this deployment configures, or one whose name begins
    with no warehouse's id is no table maintenance writes to, so its check waits the ceiling. A table in a registered
    warehouse is judged by that warehouse's status; only one in the estate's own warehouse falls to the buckets this
    deployment configures."""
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
    """A table in a warehouse whose row the catalog's database refuses maintenance, as an operator's revoked grant leaves it."""
    del moto_url
    seeding.put_warehouse(database_url, {"id": "wh-refused", "bucket": bucket, "project": "acme"})
    with psycopg.connect(database_url, autocommit=True) as owner:
        owner.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(sql.Identifier(SCHEMA, "warehouses"), sql.Identifier(ROLES.maintenance)))
    return _table(database_url=database_url, bucket=bucket, options=store, warehouse="wh-refused")


def _its_row_unreadable(*, moto_url: str, bucket: str, store: StorageOptions, database_url: str) -> Task:
    """A table whose row the catalog's database refuses maintenance, as an operator's revoked grant leaves it."""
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
    """A read that fails decides nothing: the check raises, so the worker delivers it again, and holds nothing, and it
    says so as an incomplete check, which is what its alert counts. A warehouse row that cannot be read is no answer
    about the warehouse's status either way."""
    task = placed(moto_url=moto_url, bucket=bucket, store=store, database_url=postgres_database.url)

    with caplog.at_level(logging.WARNING, logger="maintenance.services.orphan_check"), pytest.raises(OrphanCheckIncompleteError, match=unread):
        _check(task, settings(), database=maintenance_database)

    assert _outcomes(caplog) == ["incomplete"]


def _outcomes(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The outcome of each check the worker logged."""
    return [record.__dict__["outcome"] for record in caplog.records if record.getMessage() == "maintenance_orphan_check"]


def _refused(status: int) -> StorageError:
    """What a read of the table's objects raises for the store's ``status``: its client's failure mapped by the store
    seam."""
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
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    settings: Callable[..., MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """The table's objects are read through the store client, whose failures the store seam maps, and the pod's store
    session can lapse before any read: neither is an answer about the table, so each is counted and said as an
    incomplete check."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)

    def unanswered(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(orphan_check, "fs_and_base", unanswered)

    with caplog.at_level(logging.WARNING, logger="maintenance.services.orphan_check"), pytest.raises(OrphanCheckIncompleteError):
        _check(task, settings(), database=maintenance_database)

    assert _outcomes(caplog) == ["incomplete"]


@pytest.mark.parametrize(
    ("env", "denied", "policy", "answered", "raised", "outcome"),
    [
        pytest.param({"MAINTENANCE_FLOOR_RAISE_DRY_RUN": "false"}, False, None, 200, True, "raised", id="raised-at-the-catalogs-door"),
        pytest.param({"MAINTENANCE_FLOOR_RAISE_DRY_RUN": "true"}, False, None, 200, False, "stranded", id="a-dry-run-is-answered-and-writes-nothing"),
        pytest.param({"MAINTENANCE_FLOOR_RAISE_DRY_RUN": "false"}, True, None, 403, False, "stranded", id="a-catalog-denial-writes-nothing"),
        pytest.param(
            {"MAINTENANCE_FLOOR_RAISE_DRY_RUN": "false"},
            False,
            {"cleanup_enabled": False},
            None,
            False,
            "stranded",
            id="a-table-kept-whole-asks-no-raise-and-is-written-nothing",
        ),
    ],
)
def test_a_stranded_table_has_its_floor_raised_and_its_pass_held(
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    catalog: TestClient,
    settings: Callable[..., MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    denied: bool,
    policy: dict[str, object] | None,
    answered: int | None,
    raised: bool,
    outcome: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """The raise is ONE metadata-only commit, the catalog's at its floor door ([[LH-575]]), that moves the floor above the
    stranded file once a pass cleans beneath it: the check holds that pass, and its own next check past the retention
    the cleanup waits on. A dry run, answered at the same door, or a raise the catalog refuses, writes nothing and holds
    the next check at the floor; the real catalog answers the door, so what maintenance sends is what it reads. A table
    whose policy keeps its whole history is never cleaned, so a raise would buy it only a version: none is asked for."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    if policy is not None:
        seeding.put_policy(postgres_database.url, {"kind": "table", "id": TABLE, "uuid": task.uuid, **policy})
    _a_second_after(_plant(moto_url, bucket, f"_transactions/9-{uuid.uuid4()}.txn"))
    counted_as: list[dict[str, Any] | None] = []
    monkeypatch.setattr(metrics._orphan_checks, "add", lambda _amount, attributes=None, **_: counted_as.append(attributes))
    started = datetime.now(UTC)

    queue = _Queue()
    import asyncio

    with maintain_tier_door(lambda _table: task.location, catalog=catalog) as router:
        door = router["maintainer"]
        if denied:
            door.mock(return_value=httpx.Response(403, json={"code": 13, "detail": "not yours"}))
        asyncio.run(
            run_task(
                task,
                settings=settings(MAINTENANCE_FLOOR_RAISE_ENABLED="true", **env),
                queue=cast(TaskQueue, queue),
                emitter=NoopEmitter(),
                control=NoopControlEmitter(),
                database=maintenance_database,
            )
        )

    dataset = lance.dataset(task.location, storage_options=store.in_clear())
    follow_ups = [(entry.task.kind, entry.task.uuid) for entry in queue.held if entry.follow_up]
    status = door.calls.last.response.status_code if door.called else None
    assert (status, FLOOR_KEY in dataset.config(), follow_ups) == (answered, raised, [("table", task.uuid)] if raised else [])
    assert _next(queue, task, started) == ((24 * (RETENTION + DAY).days, RETENTION + DAY) if raised else (24, DAY))
    assert counted_as == [{"lance.maintenance.outcome": outcome}]


@pytest.mark.parametrize(
    ("cleaned", "raised_again"),
    [
        pytest.param(True, True, id="raised-again-once-its-floor-has-moved-past-the-stamp"),
        pytest.param(False, False, id="not-again-while-the-manifests-beneath-the-stamp-stand"),
    ],
)
def test_a_stamped_table_is_raised_again_only_once_its_floor_has_moved(
    *,
    moto_url: str,
    bucket: str,
    store: StorageOptions,
    catalog: TestClient,
    settings: Callable[..., MaintenanceSettings],
    cleaned: bool,
    raised_again: bool,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """A commit alone does not move the floor: the manifests beneath it must be cleaned. While they stand another raise
    buys only a version, so a stamped table is not raised; once a pass has cleaned them the floor sits at the raise, and
    a file stranded above it since earns a raise of its own, which a stamp refused for good would never give it.

    The cleaning is the table's own pass, which cleans beneath a standing raise from the first reclaimable version: this
    table has one, far under `MAINTENANCE_MIN_VERSIONS_TO_EXPIRE`, as a table that commits seldom has."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    seeding.put_policy(postgres_database.url, {"kind": "table", "id": TABLE, "uuid": task.uuid, "retain_versions": 1})
    lance.dataset(task.location, storage_options=store.in_clear()).update_config({FLOOR_KEY: str(time.time())})
    if cleaned:
        _check(Task(kind="table", uuid=task.uuid, location=task.location), settings(), database=maintenance_database)
        assert len(lance.dataset(task.location, storage_options=store.in_clear()).versions()) == 1
    _a_second_after(_plant(moto_url, bucket, f"_transactions/9-{uuid.uuid4()}.txn"))
    version = lance.dataset(task.location, storage_options=store.in_clear()).version

    _check(task, settings(MAINTENANCE_FLOOR_RAISE_ENABLED="true", MAINTENANCE_FLOOR_RAISE_DRY_RUN="false"), database=maintenance_database, catalog=catalog)

    assert lance.dataset(task.location, storage_options=store.in_clear()).version == (version + 1 if raised_again else version)


def test_a_raise_reads_its_floor_and_its_stamp_as_one_reading(
    *, moto_url: str, bucket: str, store: StorageOptions, catalog: TestClient, settings: Callable[..., MaintenanceSettings], catalog_database: PostgresDatabase
) -> None:
    """The floor and the last raise's stamp are judged together, so they are read off one handle: a store that answers
    the floor's reads and then fails a second open leaves no "never raised" to act on, and a table raised already, whose
    floor has not moved, is written no other version.

    Driven at the raise itself, since the fault is placed by the store requests the raise makes: measured on pylance
    13.0.0, the floor's open lists the table's ``_versions/`` once and its version listing once more, so a later listing
    is another open's. The store answers each later listing 503, as one that cannot serve it does, until the raise asks
    the catalog's floor door, so a raise that read "never raised" commits on a store that answers again."""
    task = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    lance.dataset(task.location, storage_options=store.in_clear()).update_config({FLOOR_KEY: str(time.time())})
    planted = f"_transactions/9-{uuid.uuid4()}.txn"
    stranded = [
        OrphanFile(dataset=task.location, path=planted, kind="transactions", mtime_epoch=_plant(moto_url, bucket, planted) + 1, reclaimable_by_lance=False)
    ]
    version = lance.dataset(task.location, storage_options=store.in_clear()).version
    listings: list[StoreRequest] = []

    with counted(moto_url) as proxy, maintain_tier_door(lambda _table: task.location, catalog=catalog) as router:
        floor_door = router["maintainer"]

        def _another_open_before_the_raise(request: StoreRequest) -> bool:
            if not request.lists(f"{LOCATION}/_versions/"):
                return False
            listings.append(request)
            return len(listings) > 2 and not floor_door.called

        with proxy.answering_unavailable(_another_open_before_the_raise):
            configured = settings(MAINTENANCE_S3_ENDPOINT=proxy.url, MAINTENANCE_FLOOR_RAISE_ENABLED="true", MAINTENANCE_FLOOR_RAISE_DRY_RUN="false")
            raised = raise_listing_floor(task.location, table=TABLE, stranded=stranded, settings=configured)

    after = lance.dataset(task.location, storage_options=store.in_clear()).version
    assert (raised.version, after, (raised.refused or "").startswith("already raised")) == (None, version, True), raised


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
    """A commit landing during the check writes its transaction file after the referenced set was read, so the file looks
    stranded; age is the only evidence an unverified file has (`lance_docs/lance/guide/read_and_write.md:1038-1045`), and a
    file the check cannot place before it began reading is not a finding."""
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
    """A table's pass holds a check unless one is held already (`TaskQueue.schedule_first` expects the check's schedule to
    hold nothing), so a table's first pass starts its checks and a later one replaces none."""
    check = _table(database_url=catalog_database.url, bucket=bucket, options=store)
    started = datetime.now(UTC)

    queue = _check(check.model_copy(update={"kind": "table"}), settings(), database=maintenance_database)

    assert _next(queue, check, started) == (24, DAY)
