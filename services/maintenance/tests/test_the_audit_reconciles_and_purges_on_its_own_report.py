"""What the hourly audit and the daily scan do around the drift report, which is faked here.

An audit that hands the reconciler no list of grants still completes, with most of its report marked unavailable.
"""

import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
import respx
from pydantic import SecretStr
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter, NoopControlEmitter
from maintenance.core.config import MaintenanceSettings
from maintenance.services import audit
from maintenance.services.purge import TrashPurgeReport
from maintenance.services.queue import QueueUnavailableError, QueueUnreachableError, TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.reconcile import GrantCensusReader, Reconciled, ReconcileReport, Sources
from tests import seeding


#: Any fixed time will do, since the audit never reads it.
_CHECKED_AT = "2026-09-16T14:30:00+00:00"


def _settings(**over: Any) -> MaintenanceSettings:
    return MaintenanceSettings(s3_bucket="unit-bucket", s3_secret_access_key=SecretStr("unit"), **over)


class _Reconciler:
    """Stands in for `reconcile` and `reconcile_walking`, with their signatures. It keeps each call's arguments and answers
    each with a new empty report."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.reports: list[ReconcileReport] = []

    def stand_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(audit, "reconcile", partial(self._asked, False))
        monkeypatch.setattr(audit, "reconcile_walking", partial(self._asked, True))

    async def _asked(
        self,
        walk: bool,
        settings: MaintenanceSettings,
        grants: GrantCensusReader | None = None,
        *,
        database: Database,
        control_root: str | None = None,
        namespace_root: str | None = None,
        platform_buckets: Iterable[str] | None = None,
        bucket_client: object = None,
    ) -> Reconciled:
        self.calls.append(
            {
                "walk": walk,
                "grants": grants,
                "control_root": control_root,
                "bucket_client": bucket_client,
            }
        )
        self.reports.append(ReconcileReport(checked_at=_CHECKED_AT))
        return Reconciled(report=self.reports[-1], sources=Sources())


class _Purger:
    """Stands in for `purge_expired_trash`, with its signature, and keeps the report each call was given."""

    def __init__(self) -> None:
        self.reports: list[ReconcileReport] = []

    async def __call__(
        self,
        settings: MaintenanceSettings,
        *,
        database: Database,
        report: ReconcileReport,
        control: ControlEmitter | None = None,
        control_root: str | None = None,
        data_roots: set[str] | None = None,
    ) -> TrashPurgeReport:
        self.reports.append(report)
        return TrashPurgeReport()


def _the_hourly_audit(settings: MaintenanceSettings, maintenance: OpenedPool) -> dict[str, Any]:
    """One hourly audit, on the loop that maintenance's database pool runs on."""
    return maintenance.run(audit.run_audit, settings, queue=None, control=NoopControlEmitter())


def _the_daily_scan(settings: MaintenanceSettings, maintenance: OpenedPool) -> dict[str, Any]:
    """One daily scan, on the loop that maintenance's database pool runs on."""
    return maintenance.run(audit.run_scan, settings, control=NoopControlEmitter())


def test_the_audit_hands_the_reconciler_the_catalogs_grant_census(opened_maintenance_pool: OpenedPool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Maintenance has no credential for OpenFGA, so it reads the grants through the catalog.

    It hands over no client for listing buckets, since one built when the process started may hold a key that the store has
    replaced.
    """
    reconciler = _Reconciler()
    reconciler.stand_in(monkeypatch)
    settings = _settings()

    out = _the_daily_scan(settings, opened_maintenance_pool)

    assert (out["total"], out["trash_purge"]["enabled"], out["trash_purge"]["ran"]) == (0, False, False)
    call = reconciler.calls[-1]
    assert call["grants"] is not None, "the scan handed the reconciler no grant census"
    assert (call["bucket_client"], call["control_root"]) == (None, settings.resolved_control_root)


@pytest.mark.parametrize(
    ("run", "scans_and_purges"),
    [pytest.param(_the_hourly_audit, False, id="the-hourly-audit"), pytest.param(_the_daily_scan, True, id="the-daily-scan")],
)
def test_only_the_daily_scan_walks_storage_and_purges(
    opened_maintenance_pool: OpenedPool,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[MaintenanceSettings, OpenedPool], dict[str, Any]],
    scans_and_purges: bool,
) -> None:
    """Listing every bucket's directories is too much work for each hour, and the purge needs a report that did it."""
    reconciler, purger = _Reconciler(), _Purger()
    reconciler.stand_in(monkeypatch)
    monkeypatch.setattr(audit, "purge_expired_trash", purger)

    out = run(_settings(), opened_maintenance_pool)

    assert ([call["walk"] for call in reconciler.calls], "trash_purge" in out) == ([scans_and_purges], scans_and_purges)
    # Compared by identity: an equal but older report could have the purge act on what is no longer true.
    purged_on = [id(report) for report in purger.reports]
    assert purged_on == ([id(reconciler.reports[-1])] if scans_and_purges else [])


def test_the_audit_asks_the_catalog_to_finish_every_clones_ending_it_lists(
    opened_maintenance_pool: OpenedPool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone holds a tag on its source table. When the clone ends and the tag could not be released, the catalog keeps a
    record of it, and only the catalog may write the tag. One refusal must not stop the audit."""
    _Reconciler().stand_in(monkeypatch)
    catalog = "http://catalog.test"
    settings = _settings(catalog_url=catalog).model_copy(update={"control_root": str(tmp_path)})
    finished, refused = f"{'a' * 64}/{'c' * 32}", f"{'b' * 64}/{'c' * 32}"
    listed = [{"digest": d, "filing": f, "door": "deregister", "filed_at": _CHECKED_AT} for d, f in (e.split("/") for e in (finished, refused))]

    with respx.mock(base_url=catalog, assert_all_called=True) as doors:
        doors.get("/management/v1/clone-endings").mock(return_value=httpx.Response(200, json={"endings": listed}))
        done = doors.post(f"/management/v1/clone-endings/{finished}/finish").mock(return_value=httpx.Response(200, json={"tags_released": 1, "kept": False}))
        young = doors.post(f"/management/v1/clone-endings/{refused}/finish").mock(
            return_value=httpx.Response(409, json={"code": 19, "detail": "the ending was filed less than 0:15:00 ago"})
        )
        out = _the_hourly_audit(settings, opened_maintenance_pool)

    assert (done.call_count, young.call_count) == (1, 1)
    assert (out["clone_endings"]["finished"], list(out["clone_endings"]["refused"])) == ([finished], [refused])


class _HoldingQueue:
    """A queue with `TaskQueue`'s signatures that already holds `holding`, and keeps the tasks it is given."""

    def __init__(
        self, holding: dict[tuple[str, str], set[str]], *, takes: int | None = None, then: type[QueueUnavailableError] = QueueUnreachableError
    ) -> None:
        self._holding = holding
        #: How many tasks the bus takes before it raises `then` for each later one. `None` takes them all.
        self._takes = takes
        self._then = then
        self.queued: list[Task] = []
        self.scheduled: list[tuple[Task, datetime]] = []

    async def held(self, area: str, kind: str) -> set[str]:
        return set(self._holding.get((area, kind), set()))

    async def enqueue(self, task: Task) -> bool:
        if self._takes is not None and len(self.queued) >= self._takes:
            raise self._then("the bus did not take it")
        self.queued.append(task)
        return True

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        self.scheduled.append((task, at))
        return True


def test_the_audit_queues_what_neither_a_schedule_nor_the_queue_holds(
    opened_maintenance_pool: OpenedPool, catalog_database: PostgresDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An announcement may be lost, and with it the task it asked for. The audit finds what has no task and queues one.

    A trashed table gets its trash task and no pass. An object already released gets none, or every audit would queue it
    again. What a destroying drop left gets one even when released, since only that task deletes its bytes.
    """

    _Reconciler().stand_in(monkeypatch)
    settings = _settings().model_copy(update={"control_root": str(tmp_path)})
    names = ("scheduled", "queued", "lost", "trashed", "released", "destroyed")
    # Spelled as `lakehouse.lancekit.base_refs.key_uri` names a table's location from its row.
    tables = {name: (str(uuid4()), f"file://{tmp_path}/{name}") for name in names}
    for name, (table_uuid, location) in tables.items():
        seeding.put_table(catalog_database.url, table_uuid, name=f"db${name}", location=location)
    trashed_uuid, trashed_at = tables["trashed"]
    namespace_uuid = str(uuid4())
    seeding.put_trash(catalog_database.url, tables["released"][0], name="db$released", location=tables["released"][1], released_at=datetime.now(UTC))
    seeding.put_trash(catalog_database.url, trashed_uuid, name="db$trashed", location=trashed_at)
    destroyed_uuid, destroyed_at = tables["destroyed"]
    seeding.put_trash(catalog_database.url, destroyed_uuid, name="db$destroyed", location=destroyed_at, released_at=datetime.now(UTC), residue=True)
    seeding.put_trash(catalog_database.url, namespace_uuid, name="gone", kind="namespace")
    queue = _HoldingQueue(
        {
            ("schedule", "table"): {tables["scheduled"][0]},
            ("task", "table"): {tables["queued"][0]},
            ("schedule", "orphans"): {tables["scheduled"][0]},
            ("task", "orphans"): {tables["lost"][0]},
        }
    )
    before = datetime.now(UTC)

    out = opened_maintenance_pool.run(audit.run_audit, settings, queue=cast(TaskQueue, queue), control=NoopControlEmitter())

    lost_uuid, lost_at = tables["lost"]
    queued_uuid, queued_at = tables["queued"]
    assert out["unscheduled"] == {"tables": 1, "trash": 3, "checks": 1}
    ((check, at),) = queue.scheduled
    assert (check, before <= at < before + timedelta(days=1, minutes=1)) == (Task(kind="orphans", uuid=queued_uuid, location=queued_at), True)
    assert sorted(queue.queued, key=lambda task: (task.kind, task.uuid)) == sorted(
        [
            Task(kind="table", uuid=lost_uuid, location=lost_at),
            Task(kind="trash", uuid=trashed_uuid, location=trashed_at, trashed="table"),
            Task(kind="trash", uuid=destroyed_uuid, location=destroyed_at, trashed="table"),
            Task(kind="trash", uuid=namespace_uuid, trashed="namespace"),
        ],
        key=lambda task: (task.kind, task.uuid),
    )


def _three_tables_no_task_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database_url: str) -> MaintenanceSettings:
    _Reconciler().stand_in(monkeypatch)
    for name in ("a", "b", "c"):
        seeding.put_table(database_url, str(uuid4()), name=f"db${name}", location=f"{tmp_path}/{name}")
    return _settings(orphan_check_enabled=False).model_copy(update={"control_root": str(tmp_path)})


def test_an_audit_the_bus_stops_answering_says_what_it_left_and_ends(
    opened_maintenance_pool: OpenedPool, catalog_database: PostgresDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed audit would run again from the start. So it ends here, and the next hour's audit queues what is left."""
    settings = _three_tables_no_task_holds(tmp_path, monkeypatch, catalog_database.url)
    queue = _HoldingQueue({}, takes=1)

    with caplog.at_level(logging.WARNING, logger="maintenance.services.audit"):
        out = opened_maintenance_pool.run(audit.run_audit, settings, queue=cast(TaskQueue, queue), control=NoopControlEmitter())

    assert (out["unscheduled"], len(queue.queued)) == ({"tables": 1, "trash": 0, "checks": 0}, 1)
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("maintenance_unscheduled")] == [
        "maintenance_unscheduled_left_for_the_next_audit",
        "maintenance_unscheduled_queued",
    ]


def test_an_audit_the_bus_refuses_fails_so_its_page_fires(
    opened_maintenance_pool: OpenedPool, catalog_database: PostgresDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bus would refuse again in an hour, so somebody must be told. The alert fires on an audit that does not complete."""
    settings = _three_tables_no_task_holds(tmp_path, monkeypatch, catalog_database.url)
    queue = _HoldingQueue({}, takes=1, then=QueueUnavailableError)

    with pytest.raises(QueueUnavailableError):
        opened_maintenance_pool.run(audit.run_audit, settings, queue=cast(TaskQueue, queue), control=NoopControlEmitter())
