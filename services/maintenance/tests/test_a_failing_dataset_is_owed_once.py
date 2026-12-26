"""A failed pass is tried again every `retrySeconds`, and a reader of the events should hear of the failure once.

A report owed to the bus is a row, and every failure of one dataset is the same run. Each pass that reclaimed something is a
run of its own.
"""

import psycopg
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase
from tests.traces import trace_id_of, trace_named, traceparent_named

from lakehouse.events.cloud_events import CloudEvent
from lakehouse.process.correlation import continuing
from maintenance.core.lineage_emit import OwedMaintenanceEmitter


def _owed(database: PostgresDatabase) -> list[CloudEvent]:
    """Every report owed, in the order written."""
    with psycopg.connect(database.url) as connection:
        bodies = connection.execute("SELECT body FROM rask.events_owed WHERE topic = 'lineage' ORDER BY seq").fetchall()
    return [CloudEvent.model_validate_json(body) for (body,) in bodies]


def test_a_failing_dataset_is_owed_once_and_each_reclaim_as_its_own_run(opened_maintenance_pool: OpenedPool, postgres_database: PostgresDatabase) -> None:
    """Each report is owed in the trace of the pass that made it, since the relay publishes it later from a trace of its own."""
    emitter = OwedMaintenanceEmitter(opened_maintenance_pool.database, job_namespace="compaction", dataset_namespace="lance-namespace://localhost/api/catalog")

    async def passes() -> None:
        with continuing(traceparent_named("failing")["traceparent"]):
            await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t1")
            await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t2")
            await emitter.emit_maintenance_failed(table_id="ns$b", error="maintain: t1")
        with continuing(traceparent_named("reclaiming")["traceparent"]):
            await emitter.emit_maintenance(table_id="ns$a")
            await emitter.emit_maintenance(table_id="ns$a")

    opened_maintenance_pool.loop.call(passes)

    owed = _owed(postgres_database)
    assert [(report.data["outputs"][0]["name"], report.data["eventType"]) for report in owed] == [
        ("ns$a", "FAIL"),
        ("ns$b", "FAIL"),
        ("ns$a", "COMPLETE"),
        ("ns$a", "COMPLETE"),
    ]
    assert len({report.data["run"]["runId"] for report in owed}) == 4, owed
    failing, reclaiming = trace_named("failing"), trace_named("reclaiming")
    assert [trace_id_of(report.traceparent) if report.traceparent else None for report in owed] == [failing, failing, reclaiming, reclaiming]
