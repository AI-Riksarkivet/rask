"""The task of one trashed object: it waits for the deadline, then has the catalog release the object.

It deletes bytes only for what a destroying drop left (a residue record), after the release. The bytes of a recoverable
drop are deleted by the daily scan's purge. When an undrop restored the table, the task queues a pass for it.
"""

import logging
from datetime import timedelta
from typing import Final

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter
from lakehouse.records import table_rows, trash
from lakehouse.records.trash import TrashRecord
from maintenance.core.config import MaintenanceSettings
from maintenance.services.purge import purge_record
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.trash_release import release_record


log = logging.getLogger(__name__)


#: The longest wait between two tries at deleting a residue.
_LONGEST_WAIT: Final = timedelta(days=1)


class TrashUnreadableError(RuntimeError):
    """What decides a release or a purge could not be read. Nothing was changed; try the task again."""


async def run_trash_task(task: Task, *, settings: MaintenanceSettings, queue: TaskQueue, control: ControlEmitter, database: Database) -> None:
    """Release the object `task` names once its deadline has passed, and delete what a destroying drop left of it.

    Before the deadline, or when the release or the delete is refused, the task is scheduled again for later.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        TrashUnreadableError: The warehouse registry or the estate could not be read.
    """
    async with database.reading() as session:
        record = await trash.get(session, task.uuid, kind=task.trashed)
    if record is None:
        await _pass_a_restored_table(task, queue=queue, database=database)
        return
    if record.is_released:
        if record.is_residue:
            await _reclaim_residue(task, record, settings=settings, queue=queue, control=control, database=database)
        return
    # A drop's announcement names no location, and a table restored later can only be found by it.
    task = task if task.location else task.model_copy(update={"location": record.location})
    if not record.past_deadline():
        await queue.schedule_at(task, record.deadline)
        return
    retry_at = record.read_at + timedelta(seconds=settings.retry_seconds)
    if record.owed_step is not None:
        # A request still has a step to finish on the object.
        await queue.schedule_at(task, retry_at)
        return
    released = await release_record(record, settings, database=database)
    if not released.ran:
        raise TrashUnreadableError(released.reason or "the estate could not be read")
    if released.kept:
        await queue.schedule_at(task, retry_at)
        return
    if record.is_residue:
        await _reclaim_residue(task, record, settings=settings, queue=queue, control=control, database=database)


async def _reclaim_residue(
    task: Task, record: TrashRecord, *, settings: MaintenanceSettings, queue: TaskQueue, control: ControlEmitter, database: Database
) -> None:
    """Purge a released residue record, or schedule another try when the purge refuses it, each wait twice the last.

    Raises:
        TrashUnreadableError: The warehouse registry or the estate could not be read.
    """
    purged = await purge_record(record, settings, database=database, control=control)
    if not purged.ran:
        raise TrashUnreadableError(purged.reason or "the estate could not be read")
    if purged.refused:
        wait = min(timedelta(seconds=settings.retry_seconds) * 2 ** min(record.refusals, 16), _LONGEST_WAIT)
        await queue.schedule_at(task, record.read_at + wait)


async def _pass_a_restored_table(task: Task, *, queue: TaskQueue, database: Database) -> None:
    """Queue a pass for the table when its row is live at its location again."""
    if task.trashed != "table" or not task.location:
        return
    async with database.reading() as session:
        held = await table_rows.at_path(session, task.location)
    if held is not None and held.uuid == task.uuid and not held.dropped:
        log.info("maintenance_restored_table_queued", extra={"uuid": task.uuid, "table": held.name})
        await queue.enqueue(Task(kind="table", uuid=task.uuid, location=task.location))
