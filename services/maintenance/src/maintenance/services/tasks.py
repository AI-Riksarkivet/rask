"""What each kind of task on the work queue runs, and the worker's lifetime in its process."""

import logging
from collections.abc import AsyncGenerator, Callable, Collection
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Final, get_args

from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError

from lakehouse.database import Database
from lakehouse.events.bus import BusSettings
from lakehouse.events.control_emit import ControlEmitter
from lakehouse.governed.secrets import SecretStore
from lakehouse.process.supervision import EndProcess, Supervisor, end_process
from lakehouse.process.turns import loop_turn
from lakehouse.records.maintenance_outcomes import WORKER_LOST
from maintenance.core.config import MaintenanceQueue, MaintenanceSettings
from maintenance.core.lineage_emit import MaintenanceEmitter
from maintenance.core.metrics import create_orphan_check_series, create_signature_refused_series, create_task_series, record_drift
from maintenance.services.arrival import Arrivals
from maintenance.services.audit import run_audit, run_scan
from maintenance.services.drift_counts import read_counts
from maintenance.services.orphan_check import FLOOR, run_orphan_check
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_sampler import ARRIVALS_SAMPLED, SAMPLE_SECONDS, SAMPLED_CONSUMERS, create_unsampled_series, sample_queue
from maintenance.services.queue_wire import BUS_USER, Task, TaskKind
from maintenance.services.queue_worker import Worker
from maintenance.services.reconcile import CATEGORIES
from maintenance.services.store_events import StoreEvents
from maintenance.services.table_pass import TableTask, emit_pass_lineage, emit_zero_baselines, record_failed_pass, run_table_pass
from maintenance.services.trash_task import run_trash_task


log = logging.getLogger(__name__)


async def run_task(
    task: Task, *, settings: MaintenanceSettings, queue: TaskQueue, emitter: MaintenanceEmitter, control: ControlEmitter, database: Database
) -> None:
    """Run one task off the queue; a failure of its work raises.

    A next pass or check the bus does not take is logged and left to the hourly audit, which schedules any that is
    missing: raising would run the whole pass again to retry one publish.
    """
    match task.kind:
        case "table":
            outcome = await run_in_threadpool(partial(run_table_pass, TableTask(uuid=task.uuid, location=task.location), settings, database=database))
            await emit_pass_lineage(emitter, outcome.results)
            if outcome.next_due is None:
                return
            try:
                await queue.schedule_at(task, outcome.next_due)
                if settings.orphan_check_enabled:
                    # A check already scheduled keeps its time.
                    await queue.schedule_first(Task(kind="orphans", uuid=task.uuid, location=task.location), datetime.now(UTC) + FLOOR)
            except QueueUnavailableError as exc:
                log.warning("maintenance_next_pass_unscheduled", extra={"uuid": task.uuid, "error": str(exc)[:300]})
        case "orphans":
            await _check_orphans(task, settings=settings, queue=queue, database=database)
        case "trash":
            await run_trash_task(task, settings=settings, queue=queue, control=control, database=database)
        case "audit":
            await run_audit(settings, queue=queue, control=control, database=database)
        case "scan":
            await run_scan(settings, control=control, database=database)


async def record_lost(task: Task, *, database: Database) -> None:
    """Record a table's pass as failed when every worker that took its `task` died; other kinds of task keep no outcome."""
    if task.kind == "table":
        await run_in_threadpool(partial(record_failed_pass, database, task.uuid, error_class=WORKER_LOST))


async def _check_orphans(task: Task, *, settings: MaintenanceSettings, queue: TaskQueue, database: Database) -> None:
    """Run `task`'s check and schedule the next one at the interval it chose, which the next task carries."""
    checked = await run_in_threadpool(partial(run_orphan_check, task, settings, database=database))
    now = datetime.now(UTC)
    try:
        if checked.next_check is not None:
            hours = int(checked.next_check.total_seconds() // 3600)
            await queue.schedule_at(task.model_copy(update={"interval_hours": hours}), now + checked.next_check)
    except QueueUnavailableError as exc:
        log.warning("maintenance_next_check_unscheduled", extra={"uuid": task.uuid, "error": str(exc)[:300]})


@asynccontextmanager
async def connected_queue(settings: MaintenanceQueue, loops: Supervisor) -> AsyncGenerator[TaskQueue | None]:
    """The work queue, connected under this pod's own token and drained on the way out; `None` for a stack with no bus.

    `loops` runs the renewal of the connection's session.

    Raises:
        OSError: The bus's CA bundle could not be read.
    """
    if not settings.nats_url:
        yield None
        return
    queue = await TaskQueue.connect(settings.nats_url, BusSettings(), name=BUS_USER, loops=loops)
    try:
        yield queue
    finally:
        await queue.close()


@asynccontextmanager
async def running_worker(
    settings: MaintenanceSettings,
    *,
    ready: Callable[[], bool],
    emitter: MaintenanceEmitter,
    control: ControlEmitter,
    secrets: SecretStore | None,
    database: Database,
    end: EndProcess = end_process,
) -> AsyncGenerator[TaskQueue | None]:
    """Connect the work queue and run the worker on it until the block ends; a stack with no bus runs none and yields `None`.

    A loop that ends before the worker stops, with an error or without, ends the process through `end`, so no replica stays
    Ready and does nothing (ADR 0203). On the way out the worker has `drain_seconds` to finish its task before the
    connection drains; a task cut short is delivered to another replica.

    Raises:
        OSError: The bus's CA bundle could not be read.
        ClaimsBucketMissingError: The bus holds no claims bucket.
    """
    # The session's renewal has its own supervisor, because it must run on through the drain until the connection closes.
    async with Supervisor(end=end) as session, connected_queue(settings, session) as queue:
        if queue is None:
            yield None
            return
        async with _worker_on(queue, settings, ready=ready, emitter=emitter, control=control, secrets=secrets, database=database, end=end):
            try:
                yield queue
            finally:
                # From here a fault of the renewal must not end the process, which would cut the pass being drained.
                session.wind_down()


def create_series(consumers: Collection[tuple[str, str]]) -> None:
    """Create at 0 each series an alert reads whose labels are known, where `consumers` are the ones the sampler reads.

    `maintenance.datasets.failed` is not among them: its label is the error's class.

    Call it once the MeterProvider is installed: an add made before then is dropped.
    """
    emit_zero_baselines()
    create_task_series(get_args(TaskKind.__value__))
    create_orphan_check_series()
    create_signature_refused_series()
    create_unsampled_series(consumers)


@asynccontextmanager
async def _worker_on(
    queue: TaskQueue,
    settings: MaintenanceSettings,
    *,
    ready: Callable[[], bool],
    emitter: MaintenanceEmitter,
    control: ControlEmitter,
    secrets: SecretStore | None,
    database: Database,
    end: EndProcess,
) -> AsyncGenerator[None]:
    """Run the worker's loops on `queue` until the block ends, then drain them."""
    await queue.bind_claims()
    await _assert_cadences(queue, settings)
    sampled = (*SAMPLED_CONSUMERS, ARRIVALS_SAMPLED) if settings.arrival_enabled else SAMPLED_CONSUMERS
    create_series(sampled)
    worker = Worker(
        queue,
        run=partial(run_task, settings=settings, queue=queue, emitter=emitter, control=control, database=database),
        ready=ready,
        heartbeat_seconds=settings.task_heartbeat_seconds,
        ack_wait_seconds=settings.task_ack_wait_seconds,
        max_deliver=settings.task_max_deliver,
        max_pass_seconds=settings.max_pass_seconds,
        max_seconds_by_kind=settings.max_seconds_by_kind,
        lost=partial(record_lost, database=database),
        retry_ended_seconds=settings.recheck_hours * 3600,
        store_events=StoreEvents(settings, queue, database=database).hold_passes,
        arrivals=Arrivals(settings, queue, secrets=secrets, database=database).hold_task if settings.arrival_enabled else None,
        end=end,
    )
    async with Supervisor(end=end) as loops:
        loops.keep("maintenance-tasks", worker.run_tasks)
        loops.keep("maintenance-due", worker.run_due)
        loops.keep("maintenance-store-events", worker.run_store_events)
        loops.keep("maintenance-arrivals", worker.run_arrivals)
        loops.keep("maintenance-cadences", partial(_keep_cadences, worker, queue, settings))
        loops.keep("maintenance-queue-sampler", partial(_sample_queue, worker, queue, sampled))
        loops.keep("maintenance-drift-counts", partial(_export_drift, worker, database))
        try:
            yield
        finally:
            # From here a loop that ends was drained and is no fault.
            loops.wind_down()
            await worker.drain(loops.running, settings.drain_seconds)


#: How often the audit's and the scan's schedules are written again. A schedules stream that was purged or made again has
#: lost them with every table's, and the audit is what queues those tables again. Writing one again moves no firing.
_CADENCE_SECONDS: Final = 900.0


async def _assert_cadences(queue: TaskQueue, settings: MaintenanceQueue) -> None:
    await queue.schedule_every(Task(kind="audit"), settings.audit_schedule)
    await queue.schedule_every(Task(kind="scan"), settings.scan_schedule)


async def _keep_cadences(worker: Worker, queue: TaskQueue, settings: MaintenanceQueue) -> None:
    while not worker.stopping():
        await worker.pause(_CADENCE_SECONDS)
        if worker.stopping():
            return
        try:
            with loop_turn():
                await _assert_cadences(queue, settings)
        except QueueUnavailableError as exc:
            log.warning("maintenance_cadences_unasserted", extra={"error": str(exc)[:300]})


async def _sample_queue(worker: Worker, queue: TaskQueue, consumers: Collection[tuple[str, str]]) -> None:
    while not worker.stopping():
        await sample_queue(queue, consumers)
        await worker.pause(SAMPLE_SECONDS)


_DRIFT_READ_SECONDS: Final = 60.0


async def _export_drift(worker: Worker, database: Database) -> None:
    """Export the drift report's last counts, which any replica may have written; an unanswered read keeps the last figures."""
    while not worker.stopping():
        try:
            with loop_turn():
                async with database.reading() as session:
                    counts = await read_counts(session, CATEGORIES)
        except (LanceNamespaceError, OSError) as exc:  # an OSError when the pool's credential files cannot be read
            log.warning("maintenance_drift_counts_unread", extra={"error": f"{type(exc).__name__}: {exc}"[:300]})
        else:
            record_drift(counts)
        await worker.pause(_DRIFT_READ_SECONDS)
