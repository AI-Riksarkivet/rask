"""A failed pass is tried again every `retrySeconds`, and a reader of the events should hear of the failure once.

A report owed to the bus is a row, and every failure of one dataset is the same run. Each pass that reclaimed something is a
run of its own.
"""

import psycopg
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase

from lakehouse.events.cloud_events import CloudEvent
from maintenance.core.lineage_emit import OwedMaintenanceEmitter


def _owed(database: PostgresDatabase) -> list[tuple[str, str, str]]:
    """Every report owed, in the order written: the dataset it names, its run's state and its run id."""
    with psycopg.connect(database.url) as connection:
        bodies = connection.execute("SELECT body FROM rask.events_owed WHERE topic = 'lineage' ORDER BY seq").fetchall()
    events = [CloudEvent.model_validate_json(body).data for (body,) in bodies]
    return [(event["outputs"][0]["name"], event["eventType"], event["run"]["runId"]) for event in events]


def test_a_failing_dataset_is_owed_once_and_each_reclaim_as_its_own_run(opened_maintenance_pool: OpenedPool, postgres_database: PostgresDatabase) -> None:
    emitter = OwedMaintenanceEmitter(opened_maintenance_pool.database, job_namespace="compaction", dataset_namespace="lance-namespace://localhost/api/catalog")

    async def passes() -> None:
        await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t1")
        await emitter.emit_maintenance_failed(table_id="ns$a", error="maintain: t2")
        await emitter.emit_maintenance_failed(table_id="ns$b", error="maintain: t1")
        await emitter.emit_maintenance(table_id="ns$a")
        await emitter.emit_maintenance(table_id="ns$a")

    opened_maintenance_pool.loop.call(passes)

    owed = _owed(postgres_database)
    assert [(name, state) for name, state, _ in owed] == [("ns$a", "FAIL"), ("ns$b", "FAIL"), ("ns$a", "COMPLETE"), ("ns$a", "COMPLETE")]
    assert len({run for _, _, run in owed}) == 4, owed
