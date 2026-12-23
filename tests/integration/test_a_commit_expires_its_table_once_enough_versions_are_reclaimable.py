"""The maintenance pass that follows a commit reclaims a table's old versions once there are enough of them.

It also deletes the manifests of commits that never landed, and says when the table's next pass is due.
"""

import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import boto3
import lance
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import ServiceUnavailableError, connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, DescribeTableRequest, RegisterTableRequest
from psycopg import sql
from pydantic import SecretStr

from lakehouse.database import Database
from lakehouse.lancekit.versions import committed_at
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records.maintenance_outcomes import read_outcome
from lakehouse.records.table_rows import TableRow
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services import expiry, naming, table_pass
from maintenance.services.expiry import HISTORY_FENCED, DatasetResult, FailedAt
from maintenance.services.table_pass import TableTask, held_location, run_table_pass
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, maintain_tier_door
from tests.integration.store_requests import counted
from tests.postgres_server import ROLES, PostgresDatabase


WAREHOUSE = "lance_catalog"
#: `describe_table` percent-encodes the location, and the namespace index spells the name's `%` as `%25`. A pass finds the
#: table, and its policy, only when it reads both spellings right.
TABLE = f"{WAREHOUSE}$db$räksmörgås%"
LOCATION = f"c0ffee00_{WAREHOUSE}$db$räksmörgås"
THRESHOLD = 3


@pytest.fixture
def bucket(moto_url: str) -> str:
    """A bucket of the test's own, since all moto servers in a process share one backend."""
    name = f"lake-{uuid.uuid4().hex[:8]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=name)
    return name


@pytest.fixture
def store(moto_url: str) -> StorageOptions:
    return lance_storage_options(moto_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")


#: The policy of each table here, unless a case names another.
KEEP_ONE: dict[str, Any] = {"retain_versions": 1}


def _table_with(  # noqa: PLR0913 — the table's shape and where its policy is kept
    versions: int,
    *,
    bucket: str,
    options: StorageOptions,
    database: PostgresDatabase,
    policy: dict[str, Any] | None = KEEP_ONE,
    namespace_uuid: str | None = None,
) -> TableTask:
    """Makes a registered table of `versions` versions, and returns the task that a commit to it would queue.

    With `policy=None` the table has no policy of its own. `namespace_uuid` is for a test that gives the namespace one.
    """
    root = f"s3://{bucket}"
    for i in range(versions):
        rows = pa.table({"id": pa.array([i], pa.int64())})
        lance.write_dataset(
            rows,
            f"{root}/{LOCATION}",
            mode="create" if i == 0 else "append",
            storage_options=options.in_clear(),
            data_storage_version="2.2",
            enable_stable_row_ids=True,
        )
    namespace = connect("dir", {"root": root, **{f"storage.{key}": value for key, value in options.in_clear().items()}})
    namespace.create_namespace(CreateNamespaceRequest(id=[WAREHOUSE], properties={UUID_PROPERTY: str(uuid.uuid4())}))
    namespace.create_namespace(CreateNamespaceRequest(id=[WAREHOUSE, "db"], properties={UUID_PROPERTY: namespace_uuid or str(uuid.uuid4())}))
    namespace.register_table(RegisterTableRequest(id=TABLE.split("$"), location=LOCATION))
    described = str(namespace.describe_table(DescribeTableRequest(id=TABLE.split("$"))).location)
    table_uuid = str(uuid.uuid4())
    seeding.put_table(database.url, table_uuid, name=TABLE, location=described, laid_out=False)
    if policy is not None:
        seeding.put_policy(database.url, {"kind": "table", "id": TABLE, "uuid": table_uuid, **policy})
    return TableTask(uuid=table_uuid, location=described)


@pytest.fixture
def settings(moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], MaintenanceSettings]]:
    """`settings()` reads maintenance's settings from the environment as it is when called."""
    for key, value in {
        "MAINTENANCE_S3_ENDPOINT": moto_url,
        "MAINTENANCE_S3_ACCESS_KEY_ID": "test",
        "MAINTENANCE_S3_SECRET_ACCESS_KEY": "test",
        "MAINTENANCE_S3_BUCKET": bucket,
        "MAINTENANCE_MIN_VERSIONS_TO_EXPIRE": str(THRESHOLD),
        "MAINTENANCE_CATALOG_URL": CATALOG_URL,
    }.items():
        monkeypatch.setenv(key, value)
    from maintenance.core.config import get_settings

    def _settings() -> MaintenanceSettings:
        get_settings.cache_clear()
        return get_settings()

    yield _settings
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("versions", "vended_for", "passed_at", "kept"),
    [
        pytest.param(THRESHOLD, "0", lambda _: datetime.now(UTC), THRESHOLD, id="one-short-reclaims-nothing"),
        pytest.param(THRESHOLD + 1, "0", lambda _: datetime.now(UTC), 1, id="at-the-threshold-reclaims"),
        # A client whose credential was issued while a version was current may still be reading that version.
        pytest.param(THRESHOLD + 1, "900", lambda _: datetime.now(UTC), THRESHOLD + 1, id="versions-a-live-credential-may-read-stay"),
        pytest.param(THRESHOLD + 1, "900", lambda _: datetime.now(UTC) + timedelta(hours=1), 1, id="versions-no-live-credential-may-read-go"),
        # The pass runs as the credentials issued for the first versions, a threshold of them, have ended and those for
        # the two after have not.
        pytest.param(
            THRESHOLD + 3, "900", lambda committed: committed[THRESHOLD] + timedelta(seconds=900), 3, id="a-reclaim-keeps-those-a-live-credential-may-read"
        ),
    ],
)
def test_a_commits_pass_expires_its_table_only_at_the_threshold(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    versions: int,
    vended_for: str,
    passed_at: Callable[[list[datetime]], datetime],
    kept: int,
) -> None:
    monkeypatch.setenv("MAINTENANCE_VENDED_CREDENTIAL_SECONDS", vended_for)
    task = _table_with(versions, bucket=bucket, options=store, database=postgres_database)
    committed = [committed_at(entry) for entry in lance.dataset(task.location, storage_options=store.in_clear()).versions()]

    with maintain_tier_door(lambda _table: task.location):
        outcome = run_table_pass(task, settings(), database=maintenance_database, now=passed_at(committed))

    assert (outcome.ended, len(lance.dataset(task.location, storage_options=store.in_clear()).versions())) == (None, kept)


def _last_pass(database: Database, table_uuid: str) -> tuple[bool, str | None, int | None]:
    """Returns whether the table's last pass was well, the step it failed at, and how many versions the last removal took."""
    held = database.read_blocking(partial(read_outcome, table_uuid=table_uuid))
    assert held is not None
    return held.ok, held.failed_at, None if held.last_removal is None else held.last_removal.versions


def test_a_pass_expiring_a_table_and_its_branch_asks_the_catalog_for_one_vend(
    *, bucket: str, postgres_database: PostgresDatabase, maintenance_database: Database, store: StorageOptions, settings: Callable[[], MaintenanceSettings]
) -> None:
    """The table's credential covers its branches too, which lie under the same prefix, and the pass records what it removed
    from both. A second pass fails once it has removed main's versions, and still records them."""
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database)
    dataset = lance.dataset(task.location, storage_options=store.in_clear())
    dataset.create_branch("work")
    for i in range(THRESHOLD + 1):
        lance.dataset(task.location, storage_options=store.in_clear()).checkout_version(("work", None)).insert(pa.table({"id": pa.array([10 + i], pa.int64())}))

    with maintain_tier_door(lambda _table: task.location) as doors:
        outcome = run_table_pass(task, settings(), database=maintenance_database)
        vends = doors.routes["vend"].call_count

    on_work = lance.dataset(task.location, storage_options=store.in_clear()).checkout_version(("work", None))
    expired = (len(lance.dataset(task.location, storage_options=store.in_clear()).versions()), len(on_work.versions()))
    assert (outcome.ended, expired, vends) == (None, (1, 1), 1)
    # Of main's versions one stays, and so does one of the branch's, whose first is the branch's own creation.
    assert _last_pass(maintenance_database, task.uuid) == (True, None, THRESHOLD + THRESHOLD + 1)

    # Main also keeps the version the branch began at, so the newest of these is not the only one that stays.
    for i in range(THRESHOLD + 1):
        lance.dataset(task.location, storage_options=store.in_clear()).insert(pa.table({"id": pa.array([20 + i], pa.int64())}))
    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        superuser.execute(sql.SQL("REVOKE SELECT ON rask.committed_files FROM {}").format(sql.Identifier(ROLES.maintenance)))
    with maintain_tier_door(lambda _table: task.location):
        run_table_pass(task, settings(), database=maintenance_database)

    assert _last_pass(maintenance_database, task.uuid) == (False, "committed files", THRESHOLD)


def _staged(bucket: str, moto_url: str, location: str, version: int) -> str:
    """Leaves a manifest staged for `version`, named as Lance names one, and returns its name."""
    return _left_in_versions(bucket, moto_url, location, f"{(1 << 64) - 1 - version:020d}.manifest-{uuid.uuid4()}")


def _detached(bucket: str, moto_url: str, store: StorageOptions) -> str:
    """Leaves the manifest of a detached commit, and returns its name.

    Lance makes the commit here: pylance 15.0.0's cleanup reads each such manifest, and fails on an empty one.
    """
    uri = f"s3://{bucket}/{LOCATION}"
    held = lance.dataset(uri, storage_options=store.in_clear())
    fragments = lance.fragment.write_fragments(pa.table({"id": pa.array([-1], pa.int64())}), uri, storage_options=store.in_clear())
    lance.LanceDataset.commit(uri, lance.LanceOperation.Append(fragments), read_version=held.version, detached=True, storage_options=store.in_clear())
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    listed = s3.list_objects_v2(Bucket=bucket, Prefix=f"{LOCATION}/_versions/d").get("Contents", [])
    (name,) = [entry["Key"].rsplit("/", 1)[-1] for entry in listed]
    return name


def _left_in_versions(bucket: str, moto_url: str, location: str, name: str) -> str:
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.put_object(Bucket=bucket, Key=f"{location}/_versions/{name}", Body=b"")
    return name


@pytest.mark.parametrize(
    ("staged_grace", "detached_grace", "policy", "pod_ahead", "kept", "next_pass"),
    [
        pytest.param(timedelta(0), timedelta(0), KEEP_ONE, timedelta(0), set(), timedelta(hours=24), id="a-manifest-no-commit-can-land-goes"),
        # A commit still at work may need its detached manifest, so one is kept for an hour whatever a staged one's grace.
        pytest.param(timedelta(0), None, KEEP_ONE, timedelta(0), {"detached"}, timedelta(hours=1), id="a-detached-one-stays-inside-its-own-grace"),
        # The store stamped the manifest, so its age is judged by the store's clock. The pod's runs two hours ahead here.
        pytest.param(
            timedelta(hours=1),
            None,
            KEEP_ONE,
            timedelta(hours=2),
            {"staged", "detached"},
            timedelta(hours=1),
            id="one-inside-its-grace-by-the-stores-clock-stays-until-it-ends",
        ),
        pytest.param(
            timedelta(0),
            timedelta(0),
            {"cleanup_enabled": False},
            timedelta(0),
            {"staged", "detached"},
            timedelta(hours=24),
            id="one-whose-table-keeps-its-whole-history-stays",
        ),
    ],
)
def test_a_commits_pass_removes_the_staged_manifests_no_version_will_take(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    moto_url: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    staged_grace: timedelta,
    detached_grace: timedelta | None,
    policy: dict[str, Any],
    pod_ahead: timedelta,
    kept: set[str],
    next_pass: timedelta,
) -> None:
    """A commit that lost its version to another leaves a staged manifest behind, and a catalog commit that stopped half-way
    a detached one. Lance's own cleanup removes neither.

    One staged for the version after the latest may be a commit still under way, and stays. The next pass comes when the
    first manifest that was kept may go, or a day later.
    """
    monkeypatch.setattr(expiry, "STAGED_MANIFEST_GRACE", staged_grace)
    if detached_grace is not None:
        monkeypatch.setattr(expiry, "DETACHED_MANIFEST_GRACE", detached_grace)
    task = _table_with(THRESHOLD, bucket=bucket, options=store, database=postgres_database, policy=policy)
    lost = {"staged": _staged(bucket, moto_url, LOCATION, 2), "detached": _detached(bucket, moto_url, store)}
    in_flight = _staged(bucket, moto_url, LOCATION, THRESHOLD + 1)
    now = datetime.now(UTC) + pod_ahead

    with maintain_tier_door(lambda _table: task.location):
        outcome = run_table_pass(task, settings(), database=maintenance_database, now=now)

    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    held = {entry["Key"].rsplit("/", 1)[-1] for entry in s3.list_objects_v2(Bucket=bucket, Prefix=f"{LOCATION}/_versions/").get("Contents", [])}
    assert {kind for kind, name in lost.items() if name in held} == kept
    assert in_flight in held
    due = outcome.next_due
    assert due is not None, "the pass scheduled no next pass"
    # A grace runs from the store's stamp, which holds whole seconds and lies before `now` by as long as the test took to get
    # here. On a loaded host that is seconds.
    assert timedelta(seconds=-60) < due - now - next_pass < timedelta(seconds=2), f"the table's next pass is {due - now} out"
    assert lance.dataset(task.location, storage_options=store.in_clear()).version == THRESHOLD


def _outcome(kind: str, uri: str) -> DatasetResult:
    """What a pass reports of a dataset.

    `fenced` means that a tag or a branch was being written, and `parked` that the catalog knew no table of that name.
    """
    match kind:
        case "failed":
            return DatasetResult(uri=uri).fail(FailedAt.MAINTAIN, RuntimeError("the store refused the cleanup"))
        case "fenced":
            return DatasetResult(uri=uri, skipped=HISTORY_FENCED)
        case "parked":
            parked = DatasetResult(uri=uri)
            parked.park(f"the catalog answered 404 TableNotFound for {TABLE}", gate="table_not_governed", table_id=TABLE)
            return parked
        case "refused":
            return DatasetResult(uri=uri, refused="the manifest carries a flag maintenance refuses", refused_by="manifest_flags")
        case "trashed":
            return DatasetResult(uri=uri, trashed="a-dropped-tables-uuid")
        case _:
            return DatasetResult(uri=uri)


#: Gives the time of the next pass from the pass's own time and the commit times of the table's versions, oldest first.
type _Expected = Callable[[datetime, list[datetime]], datetime]
_RETRY = timedelta(seconds=900)
_RECHECK = timedelta(hours=72)
_VENDED = timedelta(hours=2)


@pytest.mark.parametrize(
    ("policy", "staged_grace", "kind", "expected"),
    [
        pytest.param(KEEP_ONE, None, "failed", lambda now, _: now + _RETRY, id="a-failed-pass-is-retried"),
        pytest.param(KEEP_ONE, None, "fenced", lambda now, _: now + _RETRY, id="a-history-fenced-pass-is-retried"),
        # The table may have been renamed or dropped during the pass.
        pytest.param(KEEP_ONE, None, "parked", lambda now, _: now + _RETRY, id="a-table-the-catalog-parked-is-asked-again"),
        pytest.param({"retention_days": 1}, None, "refused", lambda now, _: now + _RECHECK, id="a-refused-dataset-waits-for-the-recheck"),
        pytest.param({"retention_days": 1}, None, "trashed", lambda now, _: now + _RECHECK, id="one-dropped-mid-pass-waits-for-the-recheck"),
        pytest.param(
            {"retention_days": 1}, None, "ran", lambda _, committed: committed[THRESHOLD - 1] + timedelta(days=1), id="enough-versions-come-due-as-they-age"
        ),
        # The third version stopped being current at the fourth commit. A credential issued just before that still reads it.
        pytest.param(KEEP_ONE, None, "ran", lambda _, committed: committed[THRESHOLD] + _VENDED, id="kept-versions-come-due-as-credentials-end"),
        pytest.param(
            {"retention_days": 1, "compact_interval_hours": 30}, None, "ran", lambda now, _: now + timedelta(hours=30), id="the-policy-cadence-holds-it-later"
        ),
        pytest.param(KEEP_ONE, timedelta(seconds=30), "ran", lambda now, _: now + timedelta(seconds=60), id="never-sooner-than-a-minute"),
    ],
)
def test_a_tables_next_pass_comes_when_its_first_dataset_needs_one(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    moto_url: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    policy: dict[str, Any],
    staged_grace: timedelta | None,
    kind: str,
    expected: _Expected,
) -> None:
    """What may pass by itself is tried again after 15 minutes. What a later pass would only find again waits for the
    recheck, here 72 hours."""
    monkeypatch.setenv("MAINTENANCE_RECHECK_HOURS", str(int(_RECHECK.total_seconds() // 3600)))
    monkeypatch.setenv("MAINTENANCE_VENDED_CREDENTIAL_SECONDS", str(int(_VENDED.total_seconds())))
    if staged_grace is not None:
        monkeypatch.setattr(expiry, "STAGED_MANIFEST_GRACE", staged_grace)
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, policy=policy)
    if staged_grace is not None:
        _staged(bucket, moto_url, LOCATION, 2)
    configured = settings()
    now = datetime.now(UTC)
    if "compact_interval_hours" in policy:
        record = {"kind": "table", "id": TABLE, "uuid": task.uuid, **policy}
        seeding.put_cadence_stamp(postgres_database.url, record, table_uuid=task.uuid, uri=held_location(task.location), at=now)
    held = seeding.read_table(postgres_database.url, task.uuid)
    assert held is not None
    readings = table_pass.read_for(task.location, held, configured, database=maintenance_database, now=now)
    assert readings is not None
    committed = sorted(committed_at(entry) for entry in lance.dataset(task.location, storage_options=store.in_clear()).versions())

    due = table_pass.next_due([_outcome(kind, held_location(task.location))], readings=readings, settings=configured)

    assert due == expected(now, committed)


@contextmanager
def _taken_away(database: PostgresDatabase) -> Generator[None]:
    """The database refuses every new connection while the block runs."""
    seeding.take_away(database.url)
    try:
        yield
    finally:
        seeding.give_back(database.url)


def test_a_pass_that_cannot_read_what_governs_its_table_reclaims_nothing(  # noqa: PLR0913 — the stores it reads
    *,
    bucket: str,
    moto_url: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
) -> None:
    """The policy may be a legal hold, so a pass that cannot read it must not go by the defaults. The database is away here,
    which says nothing about the table, so the pass is only tried again later."""
    namespace_uuid = str(uuid.uuid4())
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, namespace_uuid=namespace_uuid)
    seeding.put_policy(postgres_database.url, {"kind": "namespace", "id": f"{WAREHOUSE}$db", "uuid": namespace_uuid, "retain_versions": 1})
    parked: list[dict[str, Any] | None] = []
    monkeypatch.setattr(metrics._tables_parked, "add", lambda _amount, attributes=None, **_: parked.append(attributes))
    now = datetime.now(UTC)

    with counted(moto_url) as proxy, maintain_tier_door(lambda _table: task.location), _taken_away(postgres_database):
        monkeypatch.setenv("MAINTENANCE_S3_ENDPOINT", proxy.url)
        outcome = run_table_pass(task, settings(), database=maintenance_database, now=now)

    kept = len(lance.dataset(task.location, storage_options=store.in_clear()).versions())
    retried = now + timedelta(seconds=settings().retry_seconds)
    assert (kept, [result.refused_by for result in outcome.results], outcome.next_due, parked) == (THRESHOLD + 1, [], retried, [])


def test_a_pass_whose_tables_uuid_is_read_once_and_fails_runs_under_no_policy_at_all(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A policy is found by its table's uuid. Without it the pass refuses the table, even if a second read of the same row
    would succeed."""
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database)
    read = naming.row_at
    failed: list[str] = []

    def _fails_once(database: Database, location: str) -> TableRow | None:
        if not failed:
            failed.append(location)
            raise ServiceUnavailableError("the catalog's database did not answer")
        return read(database, location)

    monkeypatch.setattr(naming, "row_at", _fails_once)

    with maintain_tier_door(lambda _table: task.location):
        outcome = run_table_pass(task, settings(), database=maintenance_database, now=datetime.now(UTC))

    kept = len(lance.dataset(task.location, storage_options=store.in_clear()).versions())
    assert (failed != [], [result.refused_by for result in outcome.results], kept) == (True, ["unidentified"], THRESHOLD + 1)


def test_a_projects_hold_governs_its_buckets_table_that_has_no_policy_of_its_own(
    *,
    bucket: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
) -> None:
    """A bucket belongs to the project whose warehouse holds it."""
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, policy=None)
    seeding.put_warehouse(postgres_database.url, {"id": "acme-wh", "bucket": bucket, "project": "acme"})
    seeding.put_policy(postgres_database.url, {"kind": "project", "id": "acme", "buckets": [bucket], "cleanup_enabled": False})
    held = seeding.read_table(postgres_database.url, task.uuid)
    assert held is not None

    readings = table_pass.read_for(task.location, held, settings(), database=maintenance_database, now=datetime.now(UTC))

    assert readings is not None and readings.context.policy is not None
    assert readings.context.policy.settings.cleanup_enabled is False
