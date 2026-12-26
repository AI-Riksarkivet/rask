"""A dropped table can be restored until its deadline, which its warehouse's delete profile sets.

A `hard` profile keeps nothing. `soft` keeps a table for the profile's own days, and `estate`, or no profile, for the
estate's. After the deadline the audit has the catalog release the drop, which revokes the grants. The bytes go later.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast, override

import psycopg
import pytest
from lance_namespace import ErrorCode

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlAction, ControlObjectType
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from lakehouse.process.correlation import continuing
from maintenance.core.config import get_settings as maintenance_settings
from maintenance.services.arrival import Arrivals
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_task import run_trash_task
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.ended_traces import ended_traces
from tests.governed_catalog import ROWS, StoreTuples
from tests.integration import residue_task
from tests.integration.catalog_and_maintenance import TwoServices, audited, catalog_and_maintenance
from tests.integration.live_catalog import catalog_bus
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.integration.openfga_grants import principal_key
from tests.integration.store_requests import counted
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase
from tests.traces import trace_named, traceparent_named


PROJECT = "acme"


class _Estate:
    """A project's admin at the catalog, and the maintenance service beside it."""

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
        """Makes a warehouse with a namespace in it, and returns the namespace's full name."""
        self.post("/management/v1/warehouses", {"id": warehouse, "project": PROJECT, **({"delete_profile": profile} if profile else {})})
        name = f"{warehouse}${namespace}"
        self.post(f"/v1/namespace/{name}/create")
        return name

    def create_table(self, table: str) -> str:
        """Creates `table` and returns its uuid."""
        answer = self.catalog.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
        return str(self.post(f"/v1/table/{table}/describe")["properties"][UUID_PROPERTY])

    def location(self, table: str) -> str:
        return str(self.post(f"/v1/table/{table}/describe")["location"])

    def record(self, object_uuid: str) -> dict[str, Any] | None:
        """Returns the object's trash record, or `None` when the trash does not hold it."""
        return seeding.read_trash(self.database_url, object_uuid)

    def age(self, object_uuid: str) -> None:
        """Moves the object's drop eight days back, a day past the estate's deadline."""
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
    """An estate that keeps a drop for seven days, announces control events and has its purge off, as the chart does by default."""
    captured = ControlEmitterDouble()
    catalog_bus(monkeypatch)
    env = {
        "LANCE_TRASH_GRACE_DAYS": "7",
        "LANCE_CONTROL_EMIT_ENABLED": "true",
        "MAINTENANCE_TRASH_PURGE_ENABLED": "false",
        "MAINTENANCE_CATALOG_URL": CATALOG_URL,
    }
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
    listed = {held["id"]: held for held in estate.catalog.get("/management/v1/warehouses").json()["warehouses"]}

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
    effective = [answer.get("effective_delete_profile") for answer in (listed[f"hard-{suffix}"], reposted, cleared)]
    assert effective == [{"mode": "hard"}, {"mode": "soft", "grace_days": 2}, {"mode": "soft", "grace_days": 7}], "the cleared one takes the estate's"


class _StoppedAtItsEmit(ControlEmitterDouble):
    """The emitter of a worker that dies before it emits."""

    async def emit(self, event: CatalogControlEvent) -> None:
        raise ConnectionAbortedError(f"the worker ended before it wrote {event.action}")


def test_a_purge_is_announced_though_its_worker_stops_once_the_record_ended(estate: _Estate, maintenance_database: Database) -> None:
    """The catalog writes the event in the same transaction that ends the record, and in the trace of the task that purged."""
    hot = estate.warehouse(f"hard-{uuid.uuid4().hex[:6]}", "hot", {"mode": "hard"})
    destroyed = estate.create_table(f"{hot}$t")
    estate.post(f"/v1/table/{hot}$t/drop")

    # The worker's httpx calls carry its trace because `opentelemetry-instrument` launches it, which `ended_traces` stands for.
    with ended_traces(), continuing(traceparent_named("purge")["traceparent"]):
        residue_task.run_once(estate.catalog, maintenance_database, destroyed, maintenance_settings(), control=_StoppedAtItsEmit())

    assert estate.record(destroyed) is None
    with psycopg.connect(estate.database_url) as connection:
        owed = connection.execute(
            "SELECT topic, state, body::jsonb -> 'data' ->> 'action', body::jsonb -> 'data' ->> 'actor', split_part(body::jsonb ->> 'traceparent', '-', 2)"
            " FROM rask.events_owed WHERE body::jsonb -> 'data' ->> 'object_id' = %s",
            (f"table:{destroyed}",),
        ).fetchall()
    assert owed == [("control", "owed", "table_purged", "service:maintenance", trace_named("purge"))]


class _PastDeadline:
    """Two tables and a namespace dropped past their deadline, and two tables that must keep their grants.

    Of those two, `waiting` is still inside its window, and `live` was restored by an undrop that stopped before it had
    cleared the trash record.
    """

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
    """Runs maintenance's audit and returns what it says of the trash."""
    with catalog_doors(estate.catalog):
        return audited(estate.maintenance)["trash_release"]


def _trail(caplog: pytest.LogCaptureFixture) -> set[tuple[str, str, str]]:
    """Returns the action, outcome and resource of each release and each end on the audit trail."""
    return {
        (str(vars(r)["audit.action"]), str(vars(r)["audit.outcome"]), str(vars(r)["audit.resource"]))
        for r in caplog.records
        if vars(r).get("audit.action") in (AuditAction.TRASH_RELEASE, AuditAction.TRASH_END)
    }


def test_an_audit_releases_the_grants_of_a_drop_past_its_deadline_and_keeps_its_bytes(estate: _Estate, caplog: pytest.LogCaptureFixture) -> None:
    """Everybody who loses a grant is told, and each release is on the audit trail."""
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
    """Alice is given her grant back first, so it is the record that refuses her and not the lost grant."""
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
        told = _told("table_purged" if kind == "table" else "namespace_purged", object_uuid)
        answer = estate.catalog.request("DELETE", f"/management/v1/trash/{kind}/{object_uuid}", json={"event": told})

    assert answer.status_code == status, answer.text
    trail = _trail(caplog)
    assert trail == {(action.value, outcome.value, resource)}, sorted(trail)


class _Signing(ControlEmitterDouble):
    """Signs an event with a mark the test can read back."""

    @override
    def signed(self, event: CatalogControlEvent) -> dict[str, Any]:
        return {**super().signed(event), "rask_signature": "maintenance's"}


def test_the_sweep_of_a_drop_whose_warehouse_is_gone_announces_its_purge(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline purge refuses such a drop, so only the sweep can tell a follower that the table cannot come back."""
    raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw")
    dropped = estate.create_table(f"{raw}$t")
    location = estate.location(f"{raw}$t")
    namespace = str(estate.post(f"/v1/namespace/{raw}/describe")["properties"][UUID_PROPERTY])
    estate.post(f"/v1/table/{raw}$t/drop")
    estate.age(dropped)
    estate.post(f"/management/v1/trash/table/{dropped}/release")
    bucket = location.removeprefix("s3://").split("/", 1)[0]
    for key in estate.objects_at(location):
        estate.s3.delete_object(Bucket=bucket, Key=key)
    with psycopg.connect(estate.database_url) as superuser:
        superuser.execute("DELETE FROM rask.warehouses WHERE bucket = %s", (bucket,))
    monkeypatch.setenv("MAINTENANCE_TOMBSTONE_SWEEP_ENABLED", "true")
    monkeypatch.setenv("MAINTENANCE_TOMBSTONE_SWEEP_DRY_RUN", "false")
    maintenance_settings.cache_clear()

    with catalog_doors(estate.catalog):
        swept = audited(estate.maintenance, control=_Signing())["tombstone_sweep"]

    assert ([found["uuid"] for found in swept["swept"]], estate.record(dropped)) == ([dropped], None), swept
    with psycopg.connect(estate.database_url) as connection:
        owed = [json.loads(body) for (body,) in connection.execute("SELECT body FROM rask.events_owed WHERE body::text LIKE %s", (f"%{dropped}%",))]
    told = [event["data"] for event in owed if event.get("data", {}).get("action") == "table_purged"]
    named = [(event["object_id"], event["object_name"], event["namespace_uuid"], event["actor"], event["rask_signature"]) for event in told]
    assert named == [(f"table:{dropped}", f"{raw}$t", namespace, "service:maintenance", "maintenance's")], owed


def _released_namespace(estate: _Estate) -> str:
    """The uuid of a dropped namespace the catalog released: a trash record that names no byte."""
    raw = estate.warehouse(f"wh-{uuid.uuid4().hex[:6]}", "raw")
    estate.post(f"/v1/namespace/{raw}$gone/create")
    namespace = str(estate.post(f"/v1/namespace/{raw}$gone/describe")["properties"][UUID_PROPERTY])
    estate.post(f"/v1/namespace/{raw}$gone/drop", {"behavior": "Cascade"})
    estate.age(namespace)
    estate.post(f"/management/v1/trash/namespace/{namespace}/release")
    return namespace


def _told(action: ControlAction, object_uuid: str) -> dict[str, Any]:
    """The control event telling `action` of the object `object_uuid` names, as a request's body carries it."""
    kind: ControlObjectType = "table" if action == "table_purged" else "namespace"
    return CatalogControlEvent(action=action, object_type=kind, object_id=f"{kind}:{object_uuid}").model_dump(mode="json")


def _owed_ids(database_url: str) -> set[str]:
    with psycopg.connect(database_url) as connection:
        return {event_id for (event_id,) in connection.execute("SELECT event_id FROM rask.events_owed")}


@pytest.mark.parametrize(
    "event_for",
    [
        pytest.param(lambda _ended: _told("namespace_purged", str(uuid.uuid4())), id="another-objects-purge"),
        pytest.param(lambda ended: _told("namespace_dropped", ended), id="another-action-on-the-object"),
        pytest.param(lambda ended: {"object_id": f"namespace:{ended}"}, id="no-control-event"),
        pytest.param(lambda _ended: None, id="no-event"),
    ],
)
def test_the_end_of_a_record_refuses_an_event_that_is_not_its_objects_purge(estate: _Estate, event_for: Callable[[str], dict[str, Any] | None]) -> None:
    """The relay publishes what the end owes, so a caller who may end a record announces nothing else through it."""
    namespace = _released_namespace(estate)
    owed_before = _owed_ids(estate.database_url)

    event = event_for(namespace)
    refused = estate.catalog.request("DELETE", f"/management/v1/trash/namespace/{namespace}", json=None if event is None else {"event": event})

    assert (refused.status_code, refused.json().get("code")) == (400, ErrorCode.INVALID_INPUT), refused.text
    assert estate.record(namespace) is not None, "the refused end deleted the record"
    assert _owed_ids(estate.database_url) == owed_before


def test_a_warehouse_keeping_its_bucket_is_not_deleted_while_a_destroyed_tables_bytes_await_the_purge(estate: _Estate, maintenance_database: Database) -> None:
    """Maintenance does not read the bucket of a deleted warehouse, so the bytes would stay there for good. It deletes
    nothing in a deactivated one either, so waiting helps only once the warehouse is active."""
    suffix = uuid.uuid4().hex[:6]
    hot = estate.warehouse(f"hard-{suffix}", "hot", {"mode": "hard"})
    destroyed = estate.create_table(f"{hot}$t")
    destroyed_at = estate.location(f"{hot}$t")
    estate.post(f"/v1/table/{hot}$t/drop")
    estate.post(f"/v1/namespace/{hot}/drop")

    refused = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}")

    problem = refused.json()
    assert (refused.status_code, problem["code"], problem["type"], problem["holds"]) == (
        409,
        ErrorCode.NAMESPACE_NOT_EMPTY,
        "https://lance.org/problems/bytesawaitingpurgeerror",
        [f"{hot}$t"],
    ), refused.text
    assert "Retry once they are gone, or pass ?purge_bucket=true" in problem["detail"]
    assert ((estate.record(destroyed) or {}).get("residue"), bool(estate.objects_at(destroyed_at))) == (True, True)

    estate.post(f"/management/v1/warehouses/hard-{suffix}/deactivate")
    residue_task.run_once(estate.catalog, maintenance_database, destroyed, maintenance_settings())
    assert estate.objects_at(destroyed_at), "maintenance deleted the bytes of a deactivated warehouse"
    suspended = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}").json()
    assert (suspended["type"], suspended["holds"]) == (problem["type"], problem["holds"])
    assert "while the warehouse is deactivated: activate it and retry once they are gone, or pass ?purge_bucket=true" in suspended["detail"]

    estate.post(f"/management/v1/warehouses/hard-{suffix}/activate")
    residue_task.reclaim(estate.catalog, maintenance_database, estate.database_url, destroyed, maintenance_settings())
    deleted = estate.catalog.delete(f"/management/v1/warehouses/hard-{suffix}")
    assert (deleted.status_code, estate.objects_at(destroyed_at)) == (200, []), deleted.text


def test_a_warehouse_whose_trash_an_undrop_would_restore_is_deleted_only_with_what_it_holds(estate: _Estate) -> None:
    """An owner may undrop a table until its deadline, so only `cascade` takes that away. The table past its deadline is
    not in the refusal."""
    suffix = uuid.uuid4().hex[:6]
    raw = estate.warehouse(f"wh-{suffix}", "raw")
    kept, expired = estate.create_table(f"{raw}$kept"), estate.create_table(f"{raw}$expired")
    for name in ("kept", "expired"):
        estate.post(f"/v1/table/{raw}${name}/drop")
    estate.post(f"/v1/namespace/{raw}/drop", {"behavior": "Cascade"})
    estate.age(expired)

    plain, purging = (estate.catalog.delete(f"/management/v1/warehouses/wh-{suffix}", params=asked) for asked in ({}, {"purge_bucket": "true"}))
    recorded = estate.record(kept) is not None
    cascaded = estate.catalog.delete(f"/management/v1/warehouses/wh-{suffix}", params={"cascade": "true"})

    refused = [(answer.status_code, *(answer.json().get(member) for member in ("code", "type", "holds"))) for answer in (plain, purging)]
    held_in_trash = "https://lance.org/problems/heldintrasherror"
    assert refused == [(409, ErrorCode.NAMESPACE_NOT_EMPTY, held_in_trash, [raw, f"{raw}$kept"])] * 2, (plain.text, purging.text)
    assert (recorded, cascaded.status_code, estate.record(kept)) == (True, 200, None), cascaded.text


def test_a_destroying_drop_landed_inside_a_warehouses_delete_keeps_the_warehouse_until_its_bytes_are_purged(
    two_connections: None, estate: _Estate, catalog_database: PostgresDatabase, maintenance_database: Database
) -> None:
    """The delete has found no destroyed table, and waits for the warehouse's row, which the test holds. The drop lands
    then, so the delete must look again before it ends the row."""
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
    """The delete has read the trash, and waits for the warehouse's row, which the test holds. The drop lands then. Its
    record would outlive the warehouse, and maintenance refuses the records of a deleted one, so the delete must stop."""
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
    """The bytes of a destroyed table go when this task runs, without waiting for the hourly audit."""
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
    """Every drop has a task of its own, so a task may list only the namespace index of its own bucket. Reading the whole
    trash or every warehouse would make each drop cost as much as the estate is large."""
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
    """Gives the catalog two database connections. The tests' default of one cannot hold two requests at once."""
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "2")


def _until_expired(database: PostgresDatabase, object_uuid: str) -> None:
    """Waits until the drop's deadline has passed by the database's clock, which is the one that judges it."""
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
    """The undrop is asked in time, but the deadline passes while a lock holds it, and then the release is asked.

    Whichever claims the drop's row first wins, and the other is refused.
    """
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
        # Go on once the release waits as well, or has already been refused because the undrop holds the row.
        until_waiting_on_a_lock(catalog_database, 2, unless=release.done)
        holder.commit()
        answered = {"undrop": undrop.result(timeout=60), "release": release.result(timeout=60)}

    assert {door: answer.status_code for door, answer in answered.items()} == {"undrop": 409, "release": 409} | {winner: 200}, {
        door: answer.text for door, answer in answered.items()
    }
    row = estate.record(table_uuid)
    restored = estate.catalog.post(f"/v1/table/{table}/describe", json={}).status_code == 200
    assert (restored, row is not None and row["released_at"] is not None) == (winner == "undrop", winner == "release")


def test_two_ends_of_one_record_at_once_owe_one_purge(two_connections: None, estate: _Estate, catalog_database: PostgresDatabase) -> None:
    """Each request brings an event of its own id, and only the one that ended the record owes its event."""
    namespace = _released_namespace(estate)
    events = [_told("namespace_purged", namespace) for _ in range(2)]
    with psycopg.connect(catalog_database.url) as holder, ThreadPoolExecutor(max_workers=2) as pool:
        # A share lock lets both requests read the record and holds both at the delete of its row.
        holder.execute("LOCK TABLE rask.governed_objects IN SHARE MODE")
        ends = [pool.submit(estate.catalog.request, "DELETE", f"/management/v1/trash/namespace/{namespace}", json={"event": event}) for event in events]
        until_waiting_on_a_lock(catalog_database, 2)
        holder.commit()
        answers = [end.result(timeout=60) for end in ends]

    assert [(answer.status_code, answer.json()) for answer in answers] == [(200, {"tuples_revoked": 0})] * 2
    assert estate.record(namespace) is None
    owed = _owed_ids(estate.database_url) & {event["event_id"] for event in events}
    assert len(owed) == 1, f"the purge is owed {len(owed)} times"
