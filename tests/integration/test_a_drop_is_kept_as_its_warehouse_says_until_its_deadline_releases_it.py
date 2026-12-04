"""[[LH-228]] A drop is kept as its warehouse says, and its deadline releases its grants while its bytes await the purge.

A warehouse's ``delete_profile`` decides what a drop under it does (ADR 0146): ``hard`` destroys the table at once,
``soft`` keeps it recoverable for the profile's ``grace_days``, and a warehouse naming none, or naming ``estate``, takes
the estate's ``LANCE_TRASH_GRACE_DAYS``. The deadline is stamped on the trash record at the drop. Past it, the drop is
DropTable's, its data deleted asynchronously: on maintenance's audit the catalog revokes the trashed object's grants,
announcing a ``grant_revoked`` per principal under its own signature, and stamps the record released ([[XC-084]]), on
every audit and whether or not the purge is on. The bytes stay for the purge, which the default chart
ships off.

ONE ESTATE ON MOTO, TWO SERVICES (``catalog_and_maintenance``): the real catalog app drops through its door and files the
record, and maintenance runs its audit over the same control root, on what its worker stands on, asking the catalog's own
release door (``catalog_doors``). One in-memory ``TupleStore`` stands behind the catalog through the real
``lakehouse.governed.fga_reads`` and ``fga_writes`` functions, since the claim is which tuples remain. A table still in its window and a live
table whose undrop crashed before clearing its record are the controls: the audit must keep both tables' grants.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast

import psycopg
import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.database import Database
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from maintenance.core.config import get_settings as maintenance_settings
from maintenance.services.arrival import Arrivals
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_task import run_trash_task
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, StoreTuples
from tests.integration import residue_task
from tests.integration.catalog_and_maintenance import TwoServices, audited, catalog_and_maintenance
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.openfga_grants import principal_key
from tests.integration.store_requests import counted
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase


PROJECT = "acme"


class _Estate:
    """Project ``acme``, driven by its admin through the catalog, and the maintenance service beside it."""

    def __init__(self, both: TwoServices, control: ControlEmitterDouble, database_url: str) -> None:
        self.database_url = database_url
        self.catalog = both.catalog
        self.maintenance = both.maintenance
        assert isinstance(both.store, StoreTuples), "the estate decides on a real OpenFGA store"
        self.store = both.store
        self.s3 = both.s3
        self.control = control

    def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        answer = self.catalog.post(path, json=body or {})
        assert answer.status_code == 200, f"{path}: {answer.text}"
        return answer.json()

    def warehouse(self, warehouse: str, namespace: str, profile: dict[str, Any] | None = None) -> str:
        """``warehouse``, in its own bucket, under ``profile``, with ``namespace`` in it; the namespace's full name."""
        self.post("/management/v1/warehouses", {"id": warehouse, "project": PROJECT, **({"delete_profile": profile} if profile else {})})
        name = f"{warehouse}${namespace}"
        self.post(f"/v1/namespace/{name}/create")
        return name

    def create_table(self, table: str) -> str:
        """``table``, created with two rows; the uuid the catalog minted for it."""
        answer = self.catalog.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
        return str(self.post(f"/v1/table/{table}/describe")["properties"][UUID_PROPERTY])

    def location(self, table: str) -> str:
        return str(self.post(f"/v1/table/{table}/describe")["location"])

    def record(self, object_uuid: str) -> dict[str, Any] | None:
        """The row of the object ``object_uuid`` names while the trash holds it."""
        return seeding.read_trash(self.database_url, object_uuid)

    def age(self, object_uuid: str) -> None:
        """Move the drop of the object ``object_uuid`` names eight days into the past: a drop whose window has ended."""
        seeding.age_trash(self.database_url, object_uuid, by=timedelta(days=8))

    def objects_at(self, location: str) -> list[str]:
        bucket, _, prefix = location.removeprefix("s3://").partition("/")
        listed = self.s3.list_objects_v2(Bucket=bucket, Prefix=f"{prefix.rstrip('/')}/")
        return [str(item["Key"]) for item in listed.get("Contents", [])]


@pytest.fixture
def estate(
    moto_url: str,
    monkeypatch: pytest.MonkeyPatch,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's fixture
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's fixture
    catalog_database: PostgresDatabase,
) -> Iterator[_Estate]:
    """The catalog with the estate's seven-day grace period, as alice, and maintenance reading the same control root with
    the purge off, as the default chart ships it."""
    captured = ControlEmitterDouble()
    env = {"LANCE_TRASH_GRACE_DAYS": "7", "MAINTENANCE_TRASH_PURGE_ENABLED": "false", "MAINTENANCE_CATALOG_URL": CATALOG_URL}
    with catalog_and_maintenance(moto_url, monkeypatch, env=env, catalog_control=captured, openfga_store=openfga_store, dex_issuer=dex_issuer) as both:
        answer = both.catalog.post("/management/v1/projects", json={"id": PROJECT})
        assert answer.status_code == 200, answer.text
        yield _Estate(both, captured, catalog_database.url)


def test_a_drop_under_a_warehouse_is_kept_as_its_delete_profile_says(estate: _Estate, maintenance_database: Database) -> None:
    suffix = uuid.uuid4().hex[:6]
    hot = estate.warehouse(f"hard-{suffix}", "hot", {"mode": "hard"})
    warm = estate.warehouse(f"soft-{suffix}", "warm", {"mode": "soft", "grace_days": 2})
    destroyed = estate.create_table(f"{hot}$t")
    kept = estate.create_table(f"{warm}$t")
    destroyed_at = estate.location(f"{hot}$t")

    hard = estate.post(f"/v1/table/{hot}$t/drop")
    left = (hard.get("transaction_id"), (estate.record(destroyed) or {}).get("residue"), bool(estate.objects_at(destroyed_at)))
    tracked = estate.post(f"/v1/transaction/{hard.get('transaction_id')}/describe")["status"]
    granted = bool(estate.store.naming([f"table:{destroyed}"]))
    residue_task.reclaim(estate.catalog, maintenance_database, estate.database_url, destroyed, maintenance_settings())
    trashed = estate.post(f"/v1/table/{warm}$t/drop")
    reposted = estate.post("/management/v1/warehouses", {"id": f"soft-{suffix}", "project": PROJECT})
    cleared = estate.post("/management/v1/warehouses", {"id": f"soft-{suffix}", "project": PROJECT, "delete_profile": {"mode": "estate"}})

    assert left == (f"{hot}$t${destroyed}", True, True), "a hard warehouse's drop answers with its bytes left for the purge alone"
    assert (tracked, granted) == ("Running", True), "whoever dropped the table could not follow its deletion on the table's own grants"
    assert estate.record(destroyed) is None and estate.objects_at(destroyed_at) == [], "a hard warehouse's drop kept the table"
    assert estate.store.naming([f"table:{destroyed}"]) == {}, "a destroyed table's grants outlived its release"
    record = estate.record(kept)
    assert record is not None and trashed.get("transaction_id") == f"{warm}$t${kept}", trashed
    grace = record["deadline"] - record["dropped_at"]
    assert grace == timedelta(days=2), f"the soft warehouse's drop kept the estate's grace, not its own: {grace}"
    assert reposted["delete_profile"] == {"mode": "soft", "grace_days": 2}, "a re-POST naming no profile reset the warehouse's"
    assert "delete_profile" not in cleared, f"a re-POST naming the estate's profile kept the warehouse's own: {cleared}"


class _PastDeadline:
    """Drops in one warehouse, aged: two tables and a cascaded namespace past their deadlines, one table still in its
    window, and a live table whose undrop ended before it deleted its row, that row's deadline passed."""

    def __init__(self, estate: _Estate) -> None:
        self.raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw")
        self.expired, self.waiting, live = (estate.create_table(f"{self.raw}${name}") for name in ("expired", "waiting", "live"))
        estate.post(f"/v1/namespace/{self.raw}$gone/create")
        nested = estate.create_table(f"{self.raw}$gone$t")
        self.namespace = str(estate.post(f"/v1/namespace/{self.raw}$gone/describe")["properties"][UUID_PROPERTY])
        self.location = estate.location(f"{self.raw}$expired")
        estate.post(f"/v1/table/{self.raw}$expired/drop")
        estate.post(f"/v1/table/{self.raw}$waiting/drop")
        estate.post(f"/v1/namespace/{self.raw}$gone/drop", {"behavior": "Cascade"})
        estate.age(self.expired)
        estate.age(nested)
        estate.age(self.namespace)
        past = datetime.now(UTC) - timedelta(days=1)
        live_at = estate.location(f"{self.raw}$live")
        undrop: dict[str, Any] = {"owed_step": "undrop", "owed_by": "an-undrop-that-ended", "owed_since": datetime.now(UTC)}
        seeding.put_trash(estate.database_url, live, name=f"{self.raw}$live", location=live_at, dropped_at=past, deadline=past, **undrop)
        self.released = {f"table:{self.expired}", f"table:{nested}", f"namespace:{self.namespace}"}
        self.kept = {f"table:{self.waiting}", f"table:{live}"}


def _audit(estate: _Estate) -> dict[str, Any]:
    """Maintenance's audit, asking the catalog's own release door: its trash-release report."""
    with catalog_doors(estate.catalog):
        return audited(estate.maintenance)["trash_release"]


def _trail(caplog: pytest.LogCaptureFixture) -> set[tuple[str, str, str]]:
    """The releases and ends of a record on the audit trail, by action, outcome and resource."""
    return {
        (str(vars(r)["audit.action"]), str(vars(r)["audit.outcome"]), str(vars(r)["audit.resource"]))
        for r in caplog.records
        if vars(r).get("audit.action") in (AuditAction.TRASH_RELEASE, AuditAction.TRASH_END)
    }


def test_an_audit_releases_the_grants_of_a_drop_past_its_deadline_and_keeps_its_bytes(estate: _Estate, caplog: pytest.LogCaptureFixture) -> None:
    """Each release revokes grants on the catalog's own session and is on the audit trail as it lands."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    drops = _PastDeadline(estate)
    held = estate.store.naming(sorted(drops.released | drops.kept))
    assert all(held.get(obj) for obj in drops.released | drops.kept), f"a drop kept no grant, so releasing them would pass vacuously: {held}"

    report = _audit(estate)

    assert {f"{entry['kind']}:{entry['uuid']}" for entry in report["released"]} == drops.released, report
    remaining = estate.store.naming(sorted(drops.released | drops.kept))
    assert not any(remaining.get(obj) for obj in drops.released), f"an expired drop kept its grants: {remaining}"
    assert all(remaining.get(obj) == held[obj] for obj in drops.kept), "a drop still in its window, or a live table, lost a grant"
    revoked = {(event.object_id, (event.extra or {}).get("subject")) for event in estate.control.events if event.action == "grant_revoked"}
    alice = user_object(principal_key("alice"))
    assert {(obj, alice) for obj in drops.released} <= revoked, f"no grant_revoked told alice of each release: {revoked}"
    for obj in drops.released:
        record = estate.record(obj.split(":")[1])
        assert record is not None and record["released_at"] is not None, f"the row of {obj} was not stamped released: {record}"
    assert estate.objects_at(drops.location), "the tick deleted the bytes the purge owns"
    trail = _trail(caplog)
    assert trail == {(AuditAction.TRASH_RELEASE.value, AuditOutcome.SUCCESS.value, obj) for obj in drops.released}, sorted(trail)


def test_a_drop_the_audit_released_is_not_undropped(estate: _Estate) -> None:
    """The release ended the drop's grants, and the record refuses the undrop even of a caller who holds its rung again."""
    drops = _PastDeadline(estate)
    _audit(estate)
    estate.store.write((user_object(principal_key("alice")), "owner", f"table:{drops.expired}"))

    refused = estate.catalog.post(f"/management/v1/table/{drops.raw}$expired/undrop", json={})

    assert (refused.status_code, "grace period ended" in refused.text) == (409, True), f"an expired drop undropped: {refused.text}"


@pytest.mark.parametrize(
    ("asked", "status", "action", "outcome"),
    [
        pytest.param("release:waiting", 409, AuditAction.TRASH_RELEASE, AuditOutcome.FAILURE, id="a-release-before-the-deadline-is-refused"),
        pytest.param("end:namespace", 200, AuditAction.TRASH_END, AuditOutcome.SUCCESS, id="the-end-of-a-released-record-naming-no-bytes-lands"),
        pytest.param("end:expired", 409, AuditAction.TRASH_END, AuditOutcome.FAILURE, id="the-end-of-a-record-whose-bytes-stand-is-refused"),
    ],
)
def test_a_release_or_end_asked_at_the_catalog_is_on_the_audit_trail_as_it_lands_or_is_refused(  # noqa: PLR0913 — the case and what it reads
    estate: _Estate, caplog: pytest.LogCaptureFixture, asked: str, status: int, action: AuditAction, outcome: AuditOutcome
) -> None:
    """Each is on the trail for whoever asked, landed or refused, on the catalog's own session."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    drops = _PastDeadline(estate)
    _audit(estate)
    caplog.clear()
    door, which = asked.split(":")
    resource = {"waiting": f"table:{drops.waiting}", "namespace": f"namespace:{drops.namespace}", "expired": f"table:{drops.expired}"}[which]
    kind, object_uuid = resource.split(":")

    if door == "release":
        answer = estate.catalog.post(f"/management/v1/trash/{kind}/{object_uuid}/release", json={})
    else:
        answer = estate.catalog.delete(f"/management/v1/trash/{kind}/{object_uuid}")

    assert answer.status_code == status, answer.text
    trail = _trail(caplog)
    assert trail == {(action.value, outcome.value, resource)}, sorted(trail)


def test_a_warehouse_keeping_its_bucket_is_not_deleted_while_a_destroyed_tables_bytes_await_the_purge(estate: _Estate, maintenance_database: Database) -> None:
    """A delete that keeps the bucket ends every record of the warehouse, and maintenance reads no deleted warehouse's
    bucket: bytes a destroying drop left there would stay for good, named by nothing. So the delete is refused, naming
    the table, until the table's trash task has deleted them."""
    suffix = uuid.uuid4().hex[:6]
    hot = estate.warehouse(f"hard-{suffix}", "hot", {"mode": "hard"})
    destroyed = estate.create_table(f"{hot}$t")
    destroyed_at = estate.location(f"{hot}$t")
    estate.post(f"/v1/table/{hot}$t/drop")
    estate.post(f"/v1/namespace/{hot}/drop")

    refused = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}")

    assert (refused.status_code, refused.json().get("holds")) == (409, [f"{hot}$t"]), refused.text
    assert ((estate.record(destroyed) or {}).get("residue"), bool(estate.objects_at(destroyed_at))) == (True, True)
    residue_task.reclaim(estate.catalog, maintenance_database, estate.database_url, destroyed, maintenance_settings())
    deleted = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}")
    assert (deleted.status_code, estate.objects_at(destroyed_at)) == (200, []), deleted.text


def test_a_destroying_drop_landed_inside_a_warehouses_delete_keeps_the_warehouse_until_its_bytes_are_purged(
    two_connections: None, estate: _Estate, catalog_database: PostgresDatabase, maintenance_database: Database
) -> None:
    """The delete read no destroyed table, then a destroying drop lands while the delete waits for the warehouse's row:
    the delete judges again in the transaction that ends the row, so the warehouse stands until the table's task has
    deleted its bytes. Both requests are real, the drop sent once the database reports the delete waiting."""
    suffix = uuid.uuid4().hex[:6]
    hot = estate.warehouse(f"hard-{suffix}", "hot", {"mode": "hard"})
    destroyed = estate.create_table(f"{hot}$t")
    destroyed_at = estate.location(f"{hot}$t")
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=1) as pool:
        holder.execute("SELECT id FROM rask.warehouses WHERE id = %s FOR UPDATE", (f"hard-{suffix}",))
        delete = pool.submit(estate.catalog.delete, f"/management/v1/warehouses/hard-{suffix}?cascade=true")
        until_waiting_on_a_lock(catalog_database, 1, unless=delete.done)
        estate.post(f"/v1/table/{hot}$t/drop")
        holder.commit()
        stopped = delete.result(timeout=60)

    standing = estate.catalog.get(f"/management/v1/warehouses/hard-{suffix}").status_code
    assert (stopped.status_code != 200, standing, (estate.record(destroyed) or {}).get("residue"), bool(estate.objects_at(destroyed_at))) == (
        True,
        200,
        True,
        True,
    ), stopped.text
    residue_task.reclaim(estate.catalog, maintenance_database, estate.database_url, destroyed, maintenance_settings())
    deleted = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}?cascade=true")
    assert (deleted.status_code, estate.objects_at(destroyed_at)) == (200, []), deleted.text


def test_a_recoverable_drop_landed_inside_a_warehouses_delete_is_ended_by_the_deletes_reissue(
    two_connections: None, estate: _Estate, catalog_database: PostgresDatabase
) -> None:
    """The delete read the warehouse's trash, then a recoverable drop lands while the delete waits for the warehouse's
    row. Its record is none the delete ended, and maintenance refuses a deleted warehouse's records, so the delete stops
    with the warehouse standing and its re-issue ends the record with the rest."""
    suffix = uuid.uuid4().hex[:6]
    raw = estate.warehouse(f"wh-{suffix}", "raw")
    dropped = estate.create_table(f"{raw}$t")
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=1) as pool:
        holder.execute("SELECT id FROM rask.warehouses WHERE id = %s FOR UPDATE", (f"wh-{suffix}",))
        delete = pool.submit(estate.catalog.delete, f"/management/v1/warehouses/wh-{suffix}?cascade=true")
        until_waiting_on_a_lock(catalog_database, 1, unless=delete.done)
        estate.post(f"/v1/table/{raw}$t/drop")
        holder.commit()
        stopped = delete.result(timeout=60)

    standing = estate.catalog.get(f"/management/v1/warehouses/wh-{suffix}").status_code
    assert (stopped.status_code != 200, standing, estate.record(dropped) is not None) == (True, 200, True), stopped.text
    deleted = estate.catalog.delete(f"/management/v1/warehouses/wh-{suffix}?cascade=true")
    assert (deleted.status_code, estate.record(dropped)) == (200, None), deleted.text


@pytest.mark.parametrize("profile", [pytest.param(None, id="recoverable"), pytest.param({"mode": "hard"}, id="destroying")])
def test_the_announcement_a_drop_owes_queues_its_trash_task_on_the_commit_lane(
    estate: _Estate, profile: dict[str, Any] | None, opened_maintenance_pool: OpenedPool
) -> None:
    """The commit lane is handed the event the catalog owed for the drop, as its relay publishes it, and queues the
    table's trash task from it: a destroyed table's bytes go when that task runs, not at the next hourly audit."""
    raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw", profile)
    dropped = estate.create_table(f"{raw}$t")
    estate.post(f"/v1/table/{raw}$t/drop")
    with psycopg.connect(estate.database_url) as reader:
        owed = reader.execute(
            "SELECT body FROM rask.events_owed WHERE topic = 'lineage' AND body LIKE %s AND body LIKE '%%drop_table%%'", (f"%{dropped}%",)
        ).fetchall()
    ((announcement,),) = owed
    queue = residue_task.RecordingQueue()

    arrivals = Arrivals(maintenance_settings(), cast(TaskQueue, queue), secrets=None, database=opened_maintenance_pool.database)
    answer = opened_maintenance_pool.loop.call(arrivals.hold_task, announcement.encode())

    assert (answer, queue.queued) == ("held", [Task(kind="trash", uuid=dropped)])


def test_a_drops_trash_task_holds_itself_until_its_release_then_releases_its_record_alone(
    estate: _Estate, moto_url: str, maintenance_database: Database
) -> None:
    """The task the commit lane queues for a drop names its uuid alone. Before the deadline it holds itself until the
    record's release, carrying the record's location for the undrop check its later run makes; past the release it asks
    the catalog to release this record and no other ([[XC-084]]).

    What it reads is its record's, never the estate's: the record by its key, and whether its table stands again from the
    ``__manifest`` of the bucket its location is in. It lists no trash, no warehouse registry and no other bucket's
    manifest, which a task per drop reading them would make cost the estate's size each, counted on the wire."""
    raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw")
    dropped, other = (estate.create_table(f"{raw}${name}") for name in ("dropped", "other"))
    location = estate.location(f"{raw}$dropped")
    estate.post(f"/v1/table/{raw}$dropped/drop")
    estate.post(f"/v1/table/{raw}$other/drop")
    task = Task(kind="trash", uuid=dropped)
    queue = residue_task.RecordingQueue()

    asyncio.run(
        run_trash_task(task, settings=maintenance_settings(), queue=cast(TaskQueue, queue), control=ControlEmitterDouble(), database=maintenance_database)
    )

    filed = estate.record(dropped)
    assert filed is not None and queue.held == [(task.model_copy(update={"location": location}), filed["deadline"])], queue.held
    estate.age(dropped)
    estate.age(other)

    table_bucket = location.removeprefix("s3://").split("/", 1)[0]
    with counted(moto_url) as store, catalog_doors(estate.catalog):
        asyncio.run(
            run_trash_task(
                task,
                settings=maintenance_settings().model_copy(update={"s3_endpoint": store.url}),
                queue=cast(TaskQueue, queue),
                control=ControlEmitterDouble(),
                database=maintenance_database,
            )
        )
        asked = store.taken()

    listed = {(request.path.strip("/").split("/", 1)[0], request.query["prefix"][0].split("/", 1)[0]) for request in asked if "list-type" in request.query}
    assert listed == {(table_bucket, "__manifest")}, sorted(listed)
    released, waiting = estate.record(dropped), estate.record(other)
    assert released is not None and released["released_at"] is not None, f"the task did not release its record: {released}"
    assert waiting is not None and waiting["released_at"] is None, "the task released a record it does not name"
    assert (len(queue.held), queue.queued) == (1, []), "a released record held or queued anything more"


@pytest.fixture
def two_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    """The catalog's pool at two connections, for two requests held at once."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")


def _until_expired(database: PostgresDatabase, object_uuid: str) -> None:
    """Return once the drop's deadline has passed on the database's clock, or fail after 20 s."""
    deadline = time.monotonic() + 20
    with psycopg.connect(database.url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            row = watcher.execute("SELECT deadline <= clock_timestamp() FROM rask.governed_objects WHERE object_uuid = %s", (object_uuid,)).fetchone()
            if row is not None and row[0]:
                return
            time.sleep(0.05)
    pytest.fail("the drop's deadline never passed")


@pytest.mark.parametrize(
    ("held", "winner"),
    [
        pytest.param("LOCK TABLE rask.events_owed IN SHARE MODE", "release", id="the-undrop-held-before-its-claim"),
        pytest.param("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %(uuid)s FOR UPDATE", "undrop", id="the-undrop-held-at-its-claim"),
    ],
)
def test_an_undrop_racing_the_trashs_expiry_has_exactly_one_winner(
    two_connections: None, estate: _Estate, catalog_database: PostgresDatabase, held: LiteralString, winner: str
) -> None:
    """An undrop read its drop restorable, the deadline passes, and a release is asked while the undrop is held: each
    claims the drop's row in one statement judged on the database's clock, so exactly one acts. Held before its claim,
    the undrop finds the release's claim and is refused; held at a claim it judged inside the window, it restores the
    table and the release is refused. Both requests are real, the release sent once the database reports the undrop
    waiting."""
    raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw")
    table = f"{raw}$t"
    table_uuid = estate.create_table(table)
    estate.post(f"/v1/table/{table}/drop")
    seeding.age_trash(estate.database_url, table_uuid, by=timedelta(days=7) - timedelta(seconds=3))
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        holder.execute(held, {"uuid": table_uuid})
        undrop = pool.submit(estate.catalog.post, f"/management/v1/table/{table}/undrop", json={})
        until_waiting_on_a_lock(catalog_database, 1, unless=undrop.done)
        _until_expired(catalog_database, table_uuid)
        release = pool.submit(estate.catalog.post, f"/management/v1/trash/table/{table_uuid}/release", json={})
        # The release holds the row's claim and waits where the undrop does, or is refused while the undrop's stands.
        until_waiting_on_a_lock(catalog_database, 2, unless=release.done)
        holder.commit()
        answered = {"undrop": undrop.result(timeout=60), "release": release.result(timeout=60)}

    assert {door: answer.status_code for door, answer in answered.items()} == {"undrop": 409, "release": 409} | {winner: 200}, {
        door: answer.text for door, answer in answered.items()
    }
    row = estate.record(table_uuid)
    restored = estate.catalog.post(f"/v1/table/{table}/describe", json={}).status_code == 200
    assert (restored, row is not None and row["released_at"] is not None) == (winner == "undrop", winner == "release")
