"""A trashed object's task (ADR 0198 §2): its release at its deadline, and the pass of a table an undrop restored.

The commit lane queues the task when the catalog announces a table's drop (``drop_table``, owed with the drop's mark),
and the audit queues it for any trashed object no task or schedule holds, a namespace among them. The task holds itself
until the object's deadline (a schedule), then asks the catalog to release this object alone, read by its uuid
(:func:`maintenance.services.trash_release.release_record`): the release deletes no byte, and the purge of a recoverable
drop's bytes stays the daily scan's, gated on the drift report that scan produced. An object no longer trashed by the time
its task runs was undropped or ended; a table undropped stands again under the same uuid, so it gets a table task, as a
table the catalog makes does.

What a destroying drop left to delete is the task's own to reclaim: no request deletes a table's bytes, so the drop marks
them residue, past its deadline from the start, and the task releases the record once the drop is confirmed and then
deletes the bytes and has the catalog end it (:func:`maintenance.services.purge.purge_record`). A refusal holds the task
for a later try, each wait twice the last up to a day, so a residue no try can reclaim costs one read a day.
"""

import logging
from datetime import timedelta
from typing import Final

from fastapi.concurrency import run_in_threadpool

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter
from lakehouse.records import location_claims, trash
from lakehouse.records.trash import TrashRecord
from maintenance.core.config import MaintenanceSettings, MaintenanceStore
from maintenance.services.naming import claim_store
from maintenance.services.purge import purge_record
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_release import release_record


log = logging.getLogger(__name__)


#: The longest a residue's task waits between two tries.
_LONGEST_WAIT: Final = timedelta(days=1)


class TrashUnreadableError(RuntimeError):
    """The registry or the estate a release reads could not be read: the task is tried again."""


async def run_trash_task(task: Task, *, settings: MaintenanceSettings, queue: TaskQueue, control: ControlEmitter, database: Database) -> None:
    """Release the object ``task`` names once its deadline has passed, holding the task until then, and reclaim what a
    destroying drop left of it.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer, so nothing was decided.
        TrashUnreadableError: The warehouse registry or the estate could not be read, so nothing was decided.
    """
    async with database.reading() as session:
        record = await trash.get(session, task.uuid, kind=task.trashed)
    if record is None:
        await _pass_a_restored_table(task, settings=settings, queue=queue)
        return
    if record.is_released:
        if record.is_residue:
            await _reclaim_residue(task, record, settings=settings, queue=queue, control=control, database=database)
        return
    # Held with the object's location, which a drop's announcement does not name: when it fires on an object an undrop
    # restored, the location is how the restored table's claim is found.
    task = task if task.location else task.model_copy(update={"location": record.location})
    if not record.past_deadline():
        await queue.schedule_at(task, record.deadline)
        return
    retry_at = record.read_at + timedelta(seconds=settings.retry_seconds)
    if record.owed_step is not None:
        # A request holds the object for a step of its own, which it confirms or the catalog settles.
        await queue.schedule_at(task, retry_at)
        return
    released = await release_record(record, settings, database=database)
    if not released.ran:
        raise TrashUnreadableError(released.reason or "the estate could not be read")
    if released.kept:
        # Kept for a reason a later read may clear: a manifest unreadable now, a table registered again meanwhile.
        await queue.schedule_at(task, retry_at)
        return
    if record.is_residue:
        await _reclaim_residue(task, record, settings=settings, queue=queue, control=control, database=database)


async def _reclaim_residue(
    task: Task, record: TrashRecord, *, settings: MaintenanceSettings, queue: TaskQueue, control: ControlEmitter, database: Database
) -> None:
    """Delete the bytes the released residue ``record`` names and have the catalog end it, or hold the task for a later
    try where the purge refuses it.

    Raises:
        TrashUnreadableError: The warehouse registry or the estate could not be read, so nothing was decided.
    """
    purged = await purge_record(record, settings, database=database, control=control)
    if not purged.ran:
        raise TrashUnreadableError(purged.reason or "the estate could not be read")
    if purged.refused:
        wait = min(timedelta(seconds=settings.retry_seconds) * 2 ** min(record.refusals, 16), _LONGEST_WAIT)
        await queue.schedule_at(task, record.read_at + wait)


async def _pass_a_restored_table(task: Task, *, settings: MaintenanceStore, queue: TaskQueue) -> None:
    """Queue a pass for the table ``task`` names when its location's claim is held under its uuid again: an undrop."""
    if task.trashed != "table" or not task.location:
        return
    claims = claim_store(settings)
    held = await run_in_threadpool(location_claims.holder, claims, task.location)
    if held is not None and held.uuid == task.uuid:
        log.info("maintenance_restored_table_queued", extra={"uuid": task.uuid, "table": held.table})
        await queue.enqueue(Task(kind="table", uuid=task.uuid, location=task.location))
