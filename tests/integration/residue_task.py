"""The task maintenance runs for what a destroying drop left: no request deletes a table's bytes, so a test whose claim
is what stands once the drop has run its course runs the table's trash task here, against the real catalog app."""

import asyncio
from datetime import datetime
from typing import cast

from fastapi.testclient import TestClient
from pydantic import SecretStr

from lakehouse.database import Database
from maintenance.core.config import MaintenanceSettings
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_task import run_trash_task
from tests import seeding
from tests.control_emitter_double import ControlEmitterDouble
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors


class RecordingQueue:
    """The publishes a trash task makes, with `TaskQueue`'s signatures, recorded."""

    def __init__(self) -> None:
        self.held: list[tuple[Task, datetime]] = []
        self.queued: list[Task] = []

    async def schedule_at(self, task: Task, at: datetime) -> None:
        self.held.append((task, at))

    async def enqueue(self, task: Task) -> bool:
        self.queued.append(task)
        return True


def settings_on(store_url: str, bucket: str, *, control_root: str | None = None) -> MaintenanceSettings:
    """Maintenance's settings over the one ``bucket`` of the moto store at ``store_url``, asking `CATALOG_URL`."""
    return MaintenanceSettings(
        s3_bucket=bucket,
        s3_endpoint=store_url,
        s3_access_key_id="test",
        s3_secret_access_key=SecretStr("test"),
        control_root=control_root or f"s3://{bucket}",
        catalog_url=CATALOG_URL,
    )


def run_once(catalog: TestClient, database: Database, table_uuid: str, settings: MaintenanceSettings) -> RecordingQueue:
    """Run the trash task of the table ``table_uuid`` once, its doors answered by ``catalog``; what it published."""
    queue = RecordingQueue()
    task = Task(kind="trash", uuid=table_uuid, trashed="table")
    with catalog_doors(catalog):
        asyncio.run(run_trash_task(task, settings=settings, queue=cast(TaskQueue, queue), control=ControlEmitterDouble(), database=database))
    return queue


def reclaim(catalog: TestClient, database: Database, database_url: str, table_uuid: str, settings: MaintenanceSettings) -> None:
    """Run the trash task of the table ``table_uuid`` to its end: the record released, the bytes deleted, the row ended."""
    queue = run_once(catalog, database, table_uuid, settings)
    left = seeding.read_trash(database_url, table_uuid)
    assert (queue.held, left) == ([], None), f"the task did not reclaim what the drop left: {left}"
