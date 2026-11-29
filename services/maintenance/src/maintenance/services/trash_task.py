"""A trashed object's task (ADR 0198 §2): its release at its deadline, and the pass of a table an undrop restored.

The commit lane queues the task when the catalog announces a table's drop (``drop_table``, filed after its record), and
the audit queues it for any record no task or schedule holds, a namespace's among them. The task holds itself until the
record's deadline and :data:`lakehouse.records.trash.RELEASE_SETTLE` (a schedule), then asks the catalog to release this record
alone, read by its key (:func:`maintenance.services.trash_release.release_record`): the release deletes no byte, and the purge of
the bytes stays the daily scan's, gated on the drift report that scan produced. A record gone by the time its task runs was undropped or
ended; a table undropped stands again under the same uuid, so it gets a table task, as a table the catalog makes does.
A drop that filed no record, a destructive one, leaves its task nothing to read past that.
"""

import logging
from datetime import UTC, datetime, timedelta

from fastapi.concurrency import run_in_threadpool

from lakehouse.database import Database
from lakehouse.records import location_claims, trash
from maintenance.core.config import MaintenanceSettings, MaintenanceStore
from maintenance.services.naming import claim_store
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_release import release_record


log = logging.getLogger(__name__)


class TrashUnreadableError(RuntimeError):
    """The trash, or the registry its release reads, could not be read: the task is tried again."""


async def run_trash_task(task: Task, *, settings: MaintenanceSettings, queue: TaskQueue, database: Database, now: datetime | None = None) -> None:
    """Release ``task``'s record once its deadline has settled, holding the task until then.

    Raises:
        TrashUnreadableError: The trash or the warehouse registry could not be read, so nothing was decided.
    """
    now = now or datetime.now(UTC)
    options = settings.storage_options()
    try:
        record = await run_in_threadpool(trash.get, settings.resolved_control_root, options, task.uuid, kind=task.trashed)
    except trash.UnreadableTrashRecordError as exc:
        raise TrashUnreadableError(str(exc)) from exc
    if record is None:
        await _pass_a_restored_table(task, settings=settings, queue=queue)
        return
    if record.is_released:
        return
    # Held with the record's location, which a drop's announcement does not name: when it fires on a record an undrop
    # cleared, the location is how the restored table's claim is found.
    task = task if task.location else task.model_copy(update={"location": record.location})
    if (due := record.release_at) is None:
        return
    if due > now:
        await queue.schedule_at(task, due)
        return
    released = await release_record(record, settings, database=database, now=now)
    if not released.ran:
        raise TrashUnreadableError(released.reason or "the trash could not be read")
    if released.kept:
        # Kept for a reason a later read may clear: a manifest unreadable now, a table registered again meanwhile.
        await queue.schedule_at(task, now + timedelta(seconds=settings.retry_seconds))


async def _pass_a_restored_table(task: Task, *, settings: MaintenanceStore, queue: TaskQueue) -> None:
    """Queue a pass for the table ``task`` names when its location's claim is held under its uuid again: an undrop."""
    if task.trashed != "table" or not task.location:
        return
    claims = claim_store(settings)
    held = await run_in_threadpool(location_claims.holder, claims, task.location)
    if held is not None and held.uuid == task.uuid:
        log.info("maintenance_restored_table_queued", extra={"uuid": task.uuid, "table": held.table})
        await queue.enqueue(Task(kind="table", uuid=task.uuid, location=task.location))
