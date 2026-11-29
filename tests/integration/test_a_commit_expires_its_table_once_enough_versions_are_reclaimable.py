"""A commit's pass expires its table's versions once enough are reclaimable, and not before.

Driven through `run_table_pass` for the task the commit lane queues for a write (`maintenance.services.arrival`: the
table's uuid and the location the event names), over a moto store, for a table registered in a real `dir` namespace's
`__manifest`, under a policy keeping one version. The threshold is set through the environment, and each side of it is
one case: one reclaimable version short reclaims nothing; at the threshold every reclaimable version goes. A pass also
removes what a commit that lost its version left behind, the manifest it staged ([[LH-529]]), whether or not versions are
due, and then schedules the table's next pass for its recheck, never a minute out; under a policy that keeps the whole
history it removes nothing. A pass that cannot read what governs the table, which may be a legal hold, reclaims nothing,
whatever the policy of its namespace allows: a claim on the table's bucket it cannot read parks the table, and a read the
store or the database does not answer is retried. The time a pass schedules for the table's next is
pinned branch by branch, its clock injected.

The table's name is one the catalog percent-encodes ([[LH-319]]): the event names the URL the catalog opened,
``…$r%C3%A4ksm%C3%B6rg%C3%A5s`` as ``describe_table`` answers it, while the ``__manifest`` row and the store hold
``…$räksmörgås``. The policy is a row of the catalog's database keyed by the uuid the catalog's register door recorded in
the location's claim, read through maintenance's own pool, and the namespace carries its own uuid in its ``__manifest``
row (ADR 0173 §8, ADR 0230).
"""

import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import lance
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, DescribeTableRequest, RegisterTableRequest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from lakehouse.database import Database
from lakehouse.lancekit.versions import committed_at
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import control_prefixes, location_claims, maintenance_policies
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services import expiry, table_pass
from maintenance.services.expiry import HISTORY_FENCED, DatasetResult, FailedAt
from maintenance.services.table_pass import TableTask, held_location, run_table_pass
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, maintain_tier_door
from tests.integration.store_requests import counted
from tests.postgres_server import PostgresDatabase


#: The estate's own warehouse, the first segment of every name in its root.
WAREHOUSE = "lance_catalog"
TABLE = f"{WAREHOUSE}$db$räksmörgås"
LOCATION = f"c0ffee00_{TABLE}"
THRESHOLD = 3


@pytest.fixture
def bucket(moto_url: str) -> str:
    """A bucket of this test's own: moto's in-process backend is shared by every server in the process."""
    name = f"lake-{uuid.uuid4().hex[:8]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=name)
    return name


@pytest.fixture
def store(moto_url: str) -> StorageOptions:
    return lance_storage_options(moto_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")


#: The policy every table here is kept under, but where a case names its own.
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
    """The table at ``versions`` versions, registered under a namespace holding ``namespace_uuid`` (a fresh one by default),
    under ``policy`` (keeping one version by default; ``None`` for a table with no record of its own); the task the lane
    queues for its write: its uuid, and the location the catalog describes it at."""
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
    claims = location_claims.ClaimStore(control_root=root, storage_options=options)
    location_claims.take(claims, described, TABLE, segments=list[str](TABLE.split("$")), is_gone=lambda _claim: False, uuid=table_uuid)
    if policy is not None:
        seeding.put_policy(database.url, {"kind": "table", "id": TABLE, "uuid": table_uuid, **policy})
    return TableTask(uuid=table_uuid, location=described)


@pytest.fixture
def settings(moto_url: str, bucket: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], MaintenanceSettings]]:
    """``settings()``: the service's settings as the environment gives them, read again after a test sets more of it."""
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
    ("versions", "kept"),
    [
        pytest.param(THRESHOLD, THRESHOLD, id="one-short-reclaims-nothing"),
        pytest.param(THRESHOLD + 1, 1, id="at-the-threshold-reclaims"),
    ],
)
def test_a_commits_pass_expires_its_table_only_at_the_threshold(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    versions: int,
    kept: int,
) -> None:
    task = _table_with(versions, bucket=bucket, options=store, database=postgres_database)

    with maintain_tier_door(lambda _table: task.location):
        outcome = run_table_pass(task, settings(), database=maintenance_database)

    assert (outcome.ended, len(lance.dataset(task.location, storage_options=store.in_clear()).versions())) == (None, kept)


def test_a_pass_expiring_a_table_and_its_branch_asks_the_catalog_for_one_vend(
    *, bucket: str, postgres_database: PostgresDatabase, maintenance_database: Database, store: StorageOptions, settings: Callable[[], MaintenanceSettings]
) -> None:
    """The maintain tier is vended for the table, and its session reaches every ref under the table's prefix: maintenance
    asks no branch-scoped vend. So a pass that expires the table and a branch asks the catalog once, not once a ref."""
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


def _staged(bucket: str, moto_url: str, location: str, version: int) -> str:
    """A manifest staged for ``version`` as a stock writer stages one (`<inverted version>.manifest-<uuid>`); its name."""
    return _left_in_versions(bucket, moto_url, location, f"{(1 << 64) - 1 - version:020d}.manifest-{uuid.uuid4()}")


def _detached(bucket: str, moto_url: str, location: str) -> str:
    """A detached manifest as the catalog's commit writes one to judge it (`d<id>.manifest`, the id's top bit set); its name."""
    return _left_in_versions(bucket, moto_url, location, f"d{(1 << 63) + 7}.manifest")


def _left_in_versions(bucket: str, moto_url: str, location: str, name: str) -> str:
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.put_object(Bucket=bucket, Key=f"{location}/_versions/{name}", Body=b"")
    return name


@pytest.mark.parametrize(
    ("grace_seconds", "detached_grace", "policy", "pod_ahead", "kept", "next_pass"),
    [
        pytest.param("0", timedelta(0), KEEP_ONE, timedelta(0), set(), timedelta(hours=24), id="a-manifest-no-commit-can-land-goes"),
        # A detached manifest may belong to a commit still at work, so it is kept an hour at least whatever the grace.
        pytest.param("0", None, KEEP_ONE, timedelta(0), {"detached"}, timedelta(hours=1), id="a-detached-one-stays-inside-its-own-grace"),
        # The grace is the store's clock against the store's own stamp: a pod's clock running ahead removes nothing early,
        # and the next pass still comes when the grace ends.
        pytest.param(
            "3600",
            None,
            KEEP_ONE,
            timedelta(hours=2),
            {"staged", "detached"},
            timedelta(hours=1),
            id="one-inside-its-grace-by-the-stores-clock-stays-until-it-ends",
        ),
        pytest.param(
            "0",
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
    grace_seconds: str,
    detached_grace: timedelta | None,
    policy: dict[str, Any],
    pod_ahead: timedelta,
    kept: set[str],
    next_pass: timedelta,
) -> None:
    """A commit that lost its version to another leaves the manifest it staged, which Lance's listing skips and so
    ``cleanup_old_versions`` never reclaims ([[LH-529]]); a pass removes it once past its grace, on a table no version of
    which is due yet, and next passes the table at its recheck. So does the detached manifest a catalog commit wrote to
    judge and died before deleting, which Lance's cleanup leaves as well ([[LH-401]]; measured on pylance 13.0.0,
    2026-11-17: `cleanup_old_versions(older_than=0, delete_unverified=True)` kept both a `d5.manifest` and one with the
    top bit set). A detached one is kept an hour at least, since a commit at work still reads its own. One staged for the
    version after the latest is a commit still in flight and stays. The table's next pass comes when what it holds next comes due: the grace's end, or its
    recheck (a day, `MAINTENANCE_RECHECK_HOURS`). The grace is judged on the store's clock, which stamped the manifest,
    never on the pod's ([[LH-575]], ADR 0179)."""
    monkeypatch.setenv("MAINTENANCE_STAGED_MANIFEST_GRACE_SECONDS", grace_seconds)
    if detached_grace is not None:
        monkeypatch.setattr(expiry, "DETACHED_MANIFEST_GRACE", detached_grace)
    task = _table_with(THRESHOLD, bucket=bucket, options=store, database=postgres_database, policy=policy)
    lost = {"staged": _staged(bucket, moto_url, LOCATION, 2), "detached": _detached(bucket, moto_url, LOCATION)}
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
    # A grace runs from when the store stamped the manifest, which is before the pass began by however long the test took
    # to reach it (seconds on a loaded host) and is stamped to the second; a recheck runs from the pass's own clock.
    assert timedelta(seconds=-60) < due - now - next_pass < timedelta(seconds=2), f"the table's next pass is {due - now} out"
    assert lance.dataset(task.location, storage_options=store.in_clear()).version == THRESHOLD


def _outcome(kind: str, uri: str) -> DatasetResult:
    """A dataset's result as the pass leaves it: failed, fenced off by a ref write, parked by the catalog's answer about
    the name it asked under, refused, dropped mid-pass, or run."""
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


#: A case's key naming the cadence stamp it holds in place of the one a pass writes; no policy field.
_STAMP = "stamp"

#: Each case's next pass, from the pass's clock and the commit times of the table's superseded versions, oldest first.
type _Expected = Callable[[datetime, list[datetime]], datetime]
_RETRY = timedelta(seconds=900)
_RECHECK = timedelta(hours=72)


@pytest.mark.parametrize(
    ("policy", "staged_grace", "kind", "expected"),
    [
        pytest.param(KEEP_ONE, None, "failed", lambda now, _: now + _RETRY, id="a-failed-pass-is-retried"),
        pytest.param(KEEP_ONE, None, "fenced", lambda now, _: now + _RETRY, id="a-history-fenced-pass-is-retried"),
        # A rename or a drop landing during the pass changes the catalog's answer about the name it asked under.
        pytest.param(KEEP_ONE, None, "parked", lambda now, _: now + _RETRY, id="a-table-the-catalog-parked-is-asked-again"),
        pytest.param({"retention_days": 1}, None, "refused", lambda now, _: now + _RECHECK, id="a-refused-dataset-waits-for-the-recheck"),
        pytest.param({"retention_days": 1}, None, "trashed", lambda now, _: now + _RECHECK, id="one-dropped-mid-pass-waits-for-the-recheck"),
        pytest.param(
            {"retention_days": 1}, None, "ran", lambda _, superseded: superseded[THRESHOLD - 1] + timedelta(days=1), id="enough-versions-come-due-as-they-age"
        ),
        pytest.param(
            {"retention_days": 1, "compact_interval_hours": 30}, None, "ran", lambda now, _: now + timedelta(hours=30), id="the-policy-cadence-holds-it-later"
        ),
        # A stamp no pass wrote, carrying no offset, is no reading of when the dataset was maintained.
        pytest.param(
            {"retention_days": 1, "compact_interval_hours": 30, _STAMP: "without-an-offset"},
            None,
            "ran",
            lambda _, superseded: superseded[THRESHOLD - 1] + timedelta(days=1),
            id="a-stamp-without-an-offset-paces-nothing",
        ),
        pytest.param(KEEP_ONE, "30", "ran", lambda now, _: now + timedelta(seconds=60), id="never-sooner-than-a-minute"),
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
    staged_grace: str | None,
    kind: str,
    expected: _Expected,
) -> None:
    """The time a pass schedules for the table (`table_pass.next_due`), read afresh after the pass: a dataset the pass
    failed on, found fenced, or that the catalog parked, is tried again after the retry ([[LH-575]]); a refused one, and
    one dropped mid-pass, waits for the recheck; the versions the
    policy keeps come due as they age, held to the policy's cadence once it has stamped one; and none comes sooner than a
    minute, however soon a staged manifest's grace ends."""
    monkeypatch.setenv("MAINTENANCE_RECHECK_HOURS", str(int(_RECHECK.total_seconds() // 3600)))
    if staged_grace is not None:
        monkeypatch.setenv("MAINTENANCE_STAGED_MANIFEST_GRACE_SECONDS", staged_grace)
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, policy=policy)
    if staged_grace is not None:
        _staged(bucket, moto_url, LOCATION, 2)
    configured = settings()
    now = datetime.now(UTC)
    if "compact_interval_hours" in policy:
        record = {"kind": "table", "id": TABLE, "uuid": task.uuid, **policy}
        dataset = held_location(task.location)
        if policy.get(_STAMP) == "without-an-offset":
            seeding.put_cadence_stamp(f"s3://{bucket}", store, record, table_uuid=task.uuid, uri=dataset, at=now.replace(tzinfo=None).isoformat())
        else:
            maintenance_policies.write_state(f"s3://{bucket}", store, seeding.policy(record), table_uuid=task.uuid, uri=dataset, at=now)
    held = location_claims.holder(location_claims.ClaimStore(control_root=f"s3://{bucket}", storage_options=store), task.location)
    assert held is not None
    readings = table_pass.read_for(task.location, held, configured, database=maintenance_database, now=now)
    assert readings is not None
    versions = lance.dataset(task.location, storage_options=store.in_clear()).versions()
    superseded = sorted(committed_at(entry) for entry in versions[:-1])

    due = table_pass.next_due([_outcome(kind, held_location(task.location))], readings=readings, settings=configured)

    assert due == expected(now, superseded)


_RECHECK_DEFAULT = timedelta(hours=24)


@contextmanager
def _taken_away(database: PostgresDatabase) -> Generator[None]:
    """The test's database refusing every new connection while the block runs, as a database taken away does. Asked from
    the server's own database, since the server refuses it on a session of the database it takes away."""
    with psycopg.connect(make_conninfo(database.url, dbname="postgres"), autocommit=True) as owner:
        owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(sql.Identifier(database.name)))
        try:
            yield
        finally:
            owner.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(sql.Identifier(database.name)))


@pytest.mark.parametrize(
    ("fault", "refused_by", "next_pass"),
    [
        pytest.param("unreadable-claim", "policy_unreadable", _RECHECK_DEFAULT, id="a-claim-it-cannot-read-parks-the-table"),
        pytest.param("claim-unanswered", None, None, id="a-claim-the-store-does-not-answer-is-retried"),
        pytest.param("database-away", None, None, id="a-policy-the-database-does-not-answer-is-retried"),
    ],
)
def test_a_pass_that_cannot_read_what_governs_its_table_reclaims_nothing(  # noqa: PLR0913 — the parametrized cases and the stores they read
    *,
    bucket: str,
    moto_url: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    fault: str,
    refused_by: str | None,
    next_pass: timedelta | None,
) -> None:
    """What governs the table may be a legal hold, so a pass that cannot read it never plans on the defaults in its place,
    whatever the policy of its namespace allows. The claim on the table's bucket names the project whose policy may govern
    it: a claim that is there and cannot be read as one parks the table, counted as parked so `MaintenanceTableParked`
    pages, and waits for the recheck, since no read changes it until someone writes it again. A read the store or the
    database does not answer decides nothing and is retried."""
    namespace_uuid = str(uuid.uuid4())
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, namespace_uuid=namespace_uuid)
    seeding.put_policy(postgres_database.url, {"kind": "namespace", "id": f"{WAREHOUSE}$db", "uuid": namespace_uuid, "retain_versions": 1})
    claim = f"{control_prefixes.BUCKET_CLAIMS}/{bucket}.json"
    if fault == "unreadable-claim":
        s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        s3.put_object(Bucket=bucket, Key=claim, Body=b'{"project": ')
    parked: list[dict[str, Any] | None] = []
    monkeypatch.setattr(metrics._tables_parked, "add", lambda _amount, attributes=None, **_: parked.append(attributes))
    now = datetime.now(UTC)

    with (
        counted(moto_url) as proxy,
        maintain_tier_door(lambda _table: task.location),
        _taken_away(postgres_database) if fault == "database-away" else nullcontext(),
    ):
        monkeypatch.setenv("MAINTENANCE_S3_ENDPOINT", proxy.url)
        with proxy.answering_unavailable(lambda request: fault == "claim-unanswered" and request.path == f"/{bucket}/{claim}"):
            outcome = run_table_pass(task, settings(), database=maintenance_database, now=now)

    kept = len(lance.dataset(task.location, storage_options=store.in_clear()).versions())
    retried = now + timedelta(seconds=settings().retry_seconds)
    assert (kept, [result.refused_by for result in outcome.results], outcome.next_due) == (
        THRESHOLD + 1,
        [refused_by] if refused_by else [],
        now + next_pass if next_pass is not None else retried,
    )
    assert parked == ([{"lance.maintenance.refused_by": refused_by}] if refused_by else [])


def test_a_pass_whose_tables_uuid_is_read_once_and_fails_runs_under_no_policy_at_all(
    *,
    bucket: str,
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The uuids a table's policy is kept under are read once a pass: a claim read the store fails leaves the table
    refused for that pass, and no later read of the same claim lets it run under the defaults its own record replaces."""
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database)
    read = location_claims.read
    failed: list[str] = []

    def _fails_once(claims: location_claims.ClaimStore, location: str) -> location_claims.ClaimRead | None:
        if not failed:
            failed.append(location)
            raise OSError("SlowDown")
        return read(claims, location)

    monkeypatch.setattr(location_claims, "read", _fails_once)

    with maintain_tier_door(lambda _table: task.location):
        outcome = run_table_pass(task, settings(), database=maintenance_database, now=datetime.now(UTC))

    kept = len(lance.dataset(task.location, storage_options=store.in_clear()).versions())
    assert (failed != [], [result.refused_by for result in outcome.results], kept) == (True, ["unidentified"], THRESHOLD + 1)


def test_a_projects_hold_governs_its_buckets_table_that_has_no_policy_of_its_own(
    *,
    bucket: str,
    moto_url: str,
    store: StorageOptions,
    settings: Callable[[], MaintenanceSettings],
    postgres_database: PostgresDatabase,
    maintenance_database: Database,
) -> None:
    """The bucket's owner is read off the claim the catalog keeps on the control root, and the project's policy off the
    catalog's database: a project's hold governs a table of its bucket that has no policy of its own."""
    task = _table_with(THRESHOLD + 1, bucket=bucket, options=store, database=postgres_database, policy=None)
    seeding.put_policy(postgres_database.url, {"kind": "project", "id": "acme", "buckets": [bucket], "cleanup_enabled": False})
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.put_object(Bucket=bucket, Key=f"{control_prefixes.BUCKET_CLAIMS}/{bucket}.json", Body=b'{"project": "acme"}')
    held = location_claims.holder(location_claims.ClaimStore(control_root=f"s3://{bucket}", storage_options=store), task.location)
    assert held is not None

    readings = table_pass.read_for(task.location, held, settings(), database=maintenance_database, now=datetime.now(UTC))

    assert readings is not None and [policy.settings.cleanup_enabled for policy in readings.context.policies] == [False]
