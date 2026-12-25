"""Every worker replica exports the drift report's last count of each category, whichever replica ran the report.

An alert reads the gauge, so a replica that kept its own old count, or lost it in a restart, would hide a rise.
"""

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from time import monotonic, sleep
from typing import Any, NoReturn, cast

import boto3
import psycopg
import pytest
from psycopg import sql
from tests.exported_points import Exported
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import ROLES, PostgresDatabase

from lakehouse.events.control_emit import NoopControlEmitter
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import reconcile as mod
from maintenance.services import tasks
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import Task


type Series = Callable[[], dict[str, int | float]]


class _Buckets:
    """A store whose buckets no warehouse claims, so each is one `orphan_buckets`."""

    def __init__(self, *names: str) -> None:
        self._names = names

    def list_buckets(self) -> dict[str, Any]:
        return {"Buckets": [{"Name": name} for name in self._names]}


class _IdleBus:
    """A bus that holds nothing for the worker."""

    async def bind_claims(self) -> None:
        return None

    async def schedule_every(self, task: Task, cadence: str) -> None:
        del task, cadence

    async def pulled(self, stream: str, consumer: str, *, wait: float, answered_within: float) -> None:
        del stream, consumer, wait, answered_within
        await asyncio.sleep(0.05)

    async def stream_state(self, stream: str) -> NoReturn:
        raise QueueUnavailableError(stream)

    async def consumer_state(self, stream: str, durable: str) -> NoReturn:
        raise QueueUnavailableError(f"{stream} {durable}")

    async def close(self) -> None:
        return None


@pytest.fixture
def settings(moto_url: str) -> MaintenanceSettings:
    store = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    store.create_bucket(Bucket="lance-catalog")
    store.put_object(Bucket="lance-catalog", Key="stray.lance/_versions/1.manifest", Body=b"")
    return MaintenanceSettings.model_validate(
        {
            "s3_endpoint": moto_url,
            "s3_access_key_id": "test",
            "s3_secret_access_key": "test",
            "s3_bucket": "lance-catalog",
            "bus": {"RASK_BUS_URL": "nats://bus.test:4222", "RASK_BUS_USER": "maintenance-worker"},
        }
    )


def _report(settings: MaintenanceSettings, tmp_path: Path, maintenance: OpenedPool, buckets: _Buckets, *, walk: bool) -> mod.ReconcileReport:
    for root in ("control", "data"):
        (tmp_path / root).mkdir(exist_ok=True)
    return maintenance.run(
        mod.reconcile_walking if walk else mod.reconcile,
        settings,
        None,
        control_root=f"file://{tmp_path / 'control'}",
        namespace_root=f"file://{tmp_path / 'data'}",
        bucket_client=buckets,
    ).report


def _started_replica(settings: MaintenanceSettings, maintenance: OpenedPool, monkeypatch: pytest.MonkeyPatch) -> tuple[AbstractContextManager[object], Series]:
    """A worker of a process that has exported nothing yet, and what its drift gauge exports by category."""
    exported = Exported()
    monkeypatch.setattr(metrics, "_drift_items", exported.meter.create_gauge("maintenance.drift.items"))

    async def connect(*_args: object, **_kwargs: object) -> TaskQueue:
        return cast("TaskQueue", _IdleBus())

    def end(event: str, **extra: object) -> NoReturn:
        raise RuntimeError(f"{event}: {extra}")

    monkeypatch.setattr(TaskQueue, "connect", connect)
    worker = tasks.running_worker(
        settings, ready=lambda: True, emitter=NoopEmitter(), control=NoopControlEmitter(), secrets=None, database=maintenance.database, end=end
    )
    return maintenance.loop.wrap_async_context_manager(worker), lambda: {
        str(labels["lance.maintenance.category"]): value for labels, value in exported.points("maintenance.drift.items")
    }


def _until(holds: Callable[[], bool]) -> None:
    """Wait up to 5 s for `holds`; the caller's assertion says what did not come."""
    deadline = monotonic() + 5
    while not holds() and monotonic() < deadline:
        sleep(0.01)


def test_a_replica_that_ran_no_report_exports_each_categorys_last_count(
    settings: MaintenanceSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened_maintenance_pool: OpenedPool, postgres_database: PostgresDatabase
) -> None:
    """The hourly audit walks no storage, so the walk's categories keep the daily scan's counts: a zero there reads as clean."""
    with psycopg.connect(postgres_database.url, autocommit=True) as owner:
        owner.execute("INSERT INTO rask.drift_counts VALUES ('counted_by_an_older_release', 3)")
    scanned = _report(settings, tmp_path, opened_maintenance_pool, _Buckets("a", "b"), walk=True).counts
    audited = _report(settings, tmp_path, opened_maintenance_pool, _Buckets("a", "b", "c"), walk=False).counts
    assert (scanned["orphan_buckets"], scanned["unregistered_datasets"], audited["orphan_buckets"]) == (2, 1, 3)
    assert set(mod.WALK_CATEGORIES).isdisjoint(audited)

    replica, series = _started_replica(settings, opened_maintenance_pool, monkeypatch)
    with replica:
        _until(lambda: bool(series()))

    assert series() == scanned | audited


def test_a_database_that_refuses_the_counts_fails_no_report_and_leaves_the_figures(
    settings: MaintenanceSettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    opened_maintenance_pool: OpenedPool,
    postgres_database: PostgresDatabase,
) -> None:
    monkeypatch.setattr(tasks, "_DRIFT_READ_SECONDS", 0.05)

    def logged(event: str) -> int:
        return sum(record.getMessage() == event for record in caplog.records)

    _report(settings, tmp_path, opened_maintenance_pool, _Buckets("a", "b"), walk=False)
    replica, series = _started_replica(settings, opened_maintenance_pool, monkeypatch)
    with replica, psycopg.connect(postgres_database.url, autocommit=True) as owner:
        _until(lambda: bool(series()))
        before = series()
        owner.execute(sql.SQL("REVOKE ALL ON rask.drift_counts FROM {}").format(sql.Identifier(ROLES.maintenance)))
        refused = _report(settings, tmp_path, opened_maintenance_pool, _Buckets("a", "b", "c"), walk=False).counts
        _until(lambda: logged("maintenance_drift_counts_unread") >= 2)
        during = series()
        owner.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON rask.drift_counts TO {}").format(sql.Identifier(ROLES.maintenance)))
        _report(settings, tmp_path, opened_maintenance_pool, _Buckets("a", "b", "c"), walk=False)
        _until(lambda: series() != before)

    assert (before.get("orphan_buckets"), refused["orphan_buckets"], logged("maintenance_drift_counts_not_recorded")) == (2, 3, 1)
    assert logged("maintenance_drift_counts_unread") >= 2, "an unanswered read was not logged on each turn"
    assert during == before
    assert series() == refused, "the loop did not read again once the database answered"
