"""What a worker's loop does in one turn is one trace that names the loop.

The calls to the bus make no span of their own, and the statements a loop runs on the catalog's database would each be a
trace that says nothing of who ran it.
"""

import asyncio
import json
from datetime import UTC, datetime
from typing import NoReturn
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
from nats.aio.client import Client
from nats.aio.msg import Msg
from tests.ended_traces import EndedTraces, ended_traces, failure_of
from tests.postgres_server import PostgresDatabase

from lakehouse.database import DatabaseSettings, open_database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.process.supervision import end_process
from maintenance.core.config import DATABASE_APPLICATION_NAME, MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import tasks
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import SCHEDULES_STREAM, STORE_EVENTS_STREAM, TASKS_STREAM, Task


def _delivered(client: Client, body: bytes, *, stream: str, deliveries: int) -> Msg:
    """A JetStream delivery of `body`, for the `deliveries`-th time."""
    stamp = int(datetime.now(UTC).timestamp() * 1_000_000_000)
    return Msg(_client=client, subject="maintenance.due.table", reply=f"$JS.ACK.{stream}.worker.{deliveries}.1.1.{stamp}.0", data=body)


@pytest.mark.asyncio
async def test_each_turn_of_a_workers_loops_is_one_trace_named_after_the_loop(
    monkeypatch: pytest.MonkeyPatch, maintenance_worker_database: PostgresDatabase
) -> None:
    """The bus here delivers one fired schedule, one store event and one task whose every worker died, and then nothing. It
    takes the cadences and refuses everything else, which fails a turn though its loop goes on."""
    monkeypatch.setattr(tasks, "_CADENCE_SECONDS", 0.05)
    client = create_autospec(Client, instance=True)
    task = Task(kind="table", uuid=str(uuid4()), location="bucket/t").model_dump_json().encode()
    written = {"eventName": "s3:ObjectCreated:Put", "s3": {"bucket": {"name": "bucket"}, "object": {"key": "t/data/0.lance"}}}
    waiting = {
        SCHEDULES_STREAM: _delivered(client, task, stream=SCHEDULES_STREAM, deliveries=1),
        STORE_EVENTS_STREAM: _delivered(client, json.dumps({"Records": [written]}).encode(), stream=STORE_EVENTS_STREAM, deliveries=1),
        TASKS_STREAM: _delivered(client, task, stream=TASKS_STREAM, deliveries=1000),
    }

    async def _pulled(_queue: TaskQueue, stream: str, _consumer: str, *, wait: float, answered_within: float) -> Msg | None:
        if stream not in waiting:
            await asyncio.sleep(0.05)
        return waiting.pop(stream, None)

    async def _refused(_queue: TaskQueue, *_asked: object, **_named: object) -> NoReturn:
        raise QueueUnavailableError("the bus refuses this")

    monkeypatch.setattr("maintenance.services.queue.nats.connect", AsyncMock(return_value=client))
    monkeypatch.setattr(TaskQueue, "bind_claims", AsyncMock())
    monkeypatch.setattr(TaskQueue, "schedule_every", AsyncMock())
    monkeypatch.setattr(TaskQueue, "told", AsyncMock(return_value=True))
    monkeypatch.setattr(TaskQueue, "pulled", _pulled)
    for asked in ("enqueue", "schedule_at", "stream_state", "consumer_state"):
        monkeypatch.setattr(TaskQueue, asked, _refused)
    bus = {"RASK_BUS_URL": "nats://bus:4222", "RASK_BUS_USER": "maintenance-worker"}
    settings = MaintenanceSettings.model_validate({"s3_bucket": "b", "bus": bus})

    def told(traces: EndedTraces) -> dict[str, tuple[str | None, bool]]:
        """Each trace's name, with how it failed and whether a statement on the database is in it."""
        return {root.name: (failure_of(root), any("db.statement" in (span.attributes or {}) for span in traces.under(root))) for root in traces.roots()}

    expected = {
        "loop maintenance-due": ("QueueUnavailableError", False),
        "loop maintenance-store-events": (None, True),
        "loop maintenance-tasks": (None, True),
        "loop maintenance-cadences": (None, False),
        "loop maintenance-queue-sampler": ("QueueUnavailableError", False),
        "loop maintenance-drift-counts": (None, True),
    }
    database = open_database(DatabaseSettings(), application_name=DATABASE_APPLICATION_NAME)
    try:
        with ended_traces() as traces:
            async with tasks.running_worker(
                settings, ready=lambda: True, emitter=NoopEmitter(), control=NoopControlEmitter(), secrets=None, database=database, end=end_process
            ):
                deadline = asyncio.get_running_loop().time() + 10
                while not told(traces).keys() >= expected.keys() and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.02)
            assert told(traces) == expected
    finally:
        await database.dispose()
