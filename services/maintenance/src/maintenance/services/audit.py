"""The hourly audit and the daily scan: each reports drift, repairs what the report justifies and releases expired drops.

The audit lists no bucket and opens no table; it also queues a task for every table and trash record that holds none. The
scan walks every bucket too, and then purges expired trash if its own report is clean. The purge is off by default
(`MAINTENANCE_TRASH_PURGE_ENABLED`).

Both repair the estate from a report of their own, so the worker runs them under one claim, never at once.
"""

import logging
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, Protocol

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from lakehouse.database import Database
from lakehouse.events.control_emit import ControlEmitter
from lakehouse.naming import is_canonical_uuid
from lakehouse.records import table_rows, trash
from maintenance.core.config import MaintenanceSettings, MaintenanceStore
from maintenance.services.bucket_events import report_bucket_events
from maintenance.services.clone_endings import finish_clone_endings
from maintenance.services.credentials import (
    end_trash,
    grant_census,
)
from maintenance.services.naming import claimed_location
from maintenance.services.orphan_check import FLOOR
from maintenance.services.purge import held_by, purge_expired_trash, purged_event, refusal_log_entry
from maintenance.services.queue import QueueUnreachableError, TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.rebuild import rebuild_tuples
from maintenance.services.reconcile import CATEGORIES, GrantCensusReader, Reconciled, ReconcileReport, reconcile, reconcile_walking
from maintenance.services.reconcile import Sources as ReconcileSources
from maintenance.services.repair import repair_drift
from maintenance.services.tombstones import Tombstone, sweep_tombstones
from maintenance.services.trash_release import release_expired_trash


log = logging.getLogger(__name__)


class Reconciling(Protocol):
    """How a run builds its drift report: `reconcile` for the audit, `reconcile_walking` for the scan."""

    async def __call__(
        self, settings: MaintenanceSettings, grants: GrantCensusReader | None = None, *, database: Database, control_root: str | None = None
    ) -> Reconciled: ...


async def run_audit(settings: MaintenanceSettings, *, queue: TaskQueue | None, control: ControlEmitter, database: Database) -> dict[str, Any]:
    """Run the hourly audit and return what each step reports, as JSON values. It purges nothing."""
    payload, found = await _report_and_repair(settings, reconcile, control=control, database=database)
    if settings.store_events_expected and (bucket_events := await run_in_threadpool(report_bucket_events, settings, database)) is not None:
        payload["store_events"] = bucket_events.model_dump()
    if queue is not None:
        payload["unscheduled"] = await _queue_what_holds_nothing(settings, queue, found.sources, database=database)
    return payload


async def run_scan(settings: MaintenanceSettings, *, control: ControlEmitter, database: Database) -> dict[str, Any]:
    """Run the daily scan, then the purge of expired trash, and return what each step reports, as JSON values.

    The purge takes the report this run built. A stored one would clear it to delete from an estate that has changed since.
    """
    payload, found = await _report_and_repair(settings, reconcile_walking, control=control, database=database)
    purged = await purge_expired_trash(settings, report=found.report, database=database, control=control)
    payload["trash_purge"] = purged.model_dump(mode="json")
    # No task's result is stored, so this line is the only place the purged, planned and refused records are named.
    if purged.purged or purged.would_purge or purged.refused or purged.capped:
        log.warning(
            "trash_purge_result",
            extra={
                "dry_run": purged.dry_run,
                "purged": [f"{p.kind}:{p.id}" for p in purged.purged],
                "would_purge": [{"id": f"{p.kind}:{p.id}", "location": p.location, "expires_at": p.expires_at} for p in purged.would_purge],
                "refused": [refusal_log_entry(r) for r in purged.refused],
                "capped": purged.capped,
                "bytes_reclaimed": sum(p.bytes_deleted for p in purged.purged),
            },
        )
    return payload


async def _report_and_repair(
    settings: MaintenanceSettings, reconciling: Reconciling, *, control: ControlEmitter, database: Database
) -> tuple[dict[str, Any], Reconciled]:
    """Build one drift report, run the repairs it justifies and release every expired drop.

    Returns:
        The payload of every step, and the report with the records it was built from.
    """
    found = await reconciling(settings, partial(grant_census, settings), database=database, control_root=settings.resolved_control_root)
    report = found.report
    payload = report.model_dump(mode="json")
    summary = {
        "total": report.total,
        "counts": report.counts,
        "unavailable": [u.category for u in report.unavailable],
        "skipped": [s.category for s in report.skipped],
        # An incomplete source blocks the purge, and only its reason says what to fix.
        "incomplete": [f"{i.source}: {i.reason}" for i in report.incomplete],
        "findings": _drift_names(report),
    }
    # What could not be checked is not clean, so it is as loud as drift.
    if report.total or report.unavailable or report.incomplete:
        log.warning("reconcile_drift", extra=summary)
    else:
        log.info("reconcile_clean", extra=summary)
    # Before the purge: a tenant this restores may own datasets the purge would act on.
    rebuilt = await rebuild_tuples(settings, report=report, sources=found.sources)
    payload["tuple_rebuild"] = rebuilt.model_dump(mode="json")
    if rebuilt.written or rebuilt.unjustified or rebuilt.error:
        log.warning(
            "tuple_rebuild_result",
            extra={
                "dry_run": rebuilt.dry_run,
                "written": [f"{t.user} {t.relation} {t.object} <- {t.justified_by}" for t in rebuilt.written],
                "unjustified": [u.model_dump(exclude_none=True) for u in rebuilt.unjustified],
                "capped": rebuilt.capped,
                "error": rebuilt.error,
            },
        )
    # After the rebuild: in the other order one run could revoke a grant that the next run writes back.
    repaired = await repair_drift(settings, report=report)
    payload["drift_repair"] = repaired.model_dump(mode="json")
    if repaired.revoked or repaired.linked or repaired.kept_by_the_catalog or repaired.error:
        log.warning(
            "drift_repair_result",
            extra={
                "dry_run": repaired.dry_run,
                "revoked": [f"{r.fga_object} ({r.tuples} tuples) <- {r.justified_by}" for r in repaired.revoked],
                "linked": [tuple_written for linked in repaired.linked for tuple_written in linked.written],
                "refused": repaired.refused,
                "kept_by_the_catalog": [k.model_dump(exclude_none=True) for k in repaired.kept_by_the_catalog],
                "capped": repaired.capped,
                "error": repaired.error,
            },
        )

    # A trash record is the last pointer to its bytes, so it is ended only where its location is proven empty. The
    # catalog lists the location again before it ends the record.
    trashed = {record.uuid: record for record in found.sources.trash or []}

    def _clear(tombstone: Tombstone) -> None:
        event = control.signed(purged_event(trashed[tombstone.uuid], bytes_deleted=0))
        end_trash(tombstone.kind, tombstone.uuid, settings, event=event)

    options = settings.storage_options()
    probe = partial(held_by, storage_options=options, database=database)
    swept = await run_in_threadpool(sweep_tombstones, settings, report=report, probe=probe, delete=_clear)
    payload["tombstone_sweep"] = swept.model_dump(mode="json")
    if swept.swept or swept.refused or swept.failed:
        log.warning(
            "tombstone_sweep_result",
            extra={
                "dry_run": swept.dry_run,
                "swept": [f"{s.kind}:{s.id} <- {s.location} ({s.probed_objects} objects)" for s in swept.swept],
                "refused": [r.model_dump() for r in swept.refused],
                "capped": swept.capped,
                "failed": [f.model_dump() for f in swept.failed],
            },
        )
    # Needs neither a clean report nor the purge's opt-in, since a release deletes no byte. It comes before the purge,
    # which takes only released records.
    payload["trash_release"] = await _release_expired_trash(settings, database)
    payload["clone_endings"] = (await finish_clone_endings(settings)).model_dump(mode="json")
    return payload, found


async def _release_expired_trash(settings: MaintenanceSettings, database: Database) -> dict[str, Any]:
    """Release the drops past their deadline, and name each in the log, since a release removes every grant on it."""
    released = await release_expired_trash(settings, database=database)
    if released.released or released.kept or released.capped or released.reason:
        log.warning(
            "trash_release_result",
            extra={
                "released": [f"{r.kind}:{r.uuid} ({r.tuples_revoked} tuples) <- {r.id}" for r in released.released],
                "refused": [{"id": f"{r.kind}:{r.id}", "reason": r.reason} for r in released.refused],
                "failed": [{"id": f"{f.kind}:{f.id}", "error": f.error} for f in released.failed],
                "capped": released.capped,
                "reason": released.reason,
            },
        )
    return released.model_dump(mode="json")


_DRIFT_NAMES_PER_CATEGORY = 10


def _drift_names(report: ReconcileReport) -> dict[str, list[str]]:
    """The names behind each non-zero count, at most `_DRIFT_NAMES_PER_CATEGORY` a category; a cut list says so."""
    named: dict[str, list[str]] = {}
    for category in CATEGORIES:
        findings = getattr(report, category, None)
        if not findings:
            continue
        ids = [_finding_identity(f) for f in findings[:_DRIFT_NAMES_PER_CATEGORY]]
        if len(findings) > _DRIFT_NAMES_PER_CATEGORY:
            ids.append(f"… {len(findings) - _DRIFT_NAMES_PER_CATEGORY} more (truncated)")
        named[category] = ids
    return named


def _finding_identity(finding: BaseModel) -> str:
    """The value of the first identifying field the finding has, or the whole finding as text when it has none."""
    dumped = finding.model_dump()
    # `location` comes last: a trash record has one too, and its `id` names it.
    for field in ("fga_object", "bucket", "namespace", "path", "task", "id", "location"):
        if value := dumped.get(field):
            return str(value)
    return str(dumped)


async def _queue_what_holds_nothing(settings: MaintenanceSettings, queue: TaskQueue, sources: ReconcileSources, *, database: Database) -> dict[str, int]:
    """Queue a pass for each table, a task for each trash record and a check for each table that holds none.

    Announcements and earlier passes schedule these, so what is found here lost its announcement or its schedule. A
    dropped namespace is always found here, since nothing announces it.

    Args:
        settings: The service's settings.
        queue: The work queue.
        sources: The records the drift report read. Tables or trash it could not read are read again here.
        database: The catalog's database.

    Returns:
        How many of each were queued, under `tables`, `trash` and `checks`.
    """
    tables = sources.live_tables()
    if tables is None:
        async with database.reading() as session:
            tables = _held_tables(settings, await table_rows.every_table(session))
    records = sources.trash if sources.trash is not None and not sources.trash_error else None
    if records is None:
        async with database.reading() as session:
            records = await trash.every(session)
    trashed = {record.uuid: record for record in records}
    queued = {"tables": 0, "trash": 0, "checks": 0}
    # `Task` refuses a record named by anything but a uuid, and one such record must not end the audit for the rest.
    unnamed = sorted(uuid for uuid in (*tables, *trashed) if not is_canonical_uuid(uuid))
    if unnamed:
        log.error("maintenance_audit_record_names_no_uuid", extra={"uuids": unnamed[:20], "count": len(unnamed)})
    live = {uuid: at for uuid, at in tables.items() if uuid not in trashed and uuid not in unnamed}
    named = {uuid: record for uuid, record in trashed.items() if uuid not in unnamed}
    try:
        async for taken in _queued(settings, queue, tables=live, trashed=named):
            queued[taken] += 1
    except QueueUnreachableError as exc:
        # Raising would run the whole audit again, repairs included, for what the next audit finds anyway. A refusal by
        # the bus is raised: it would be the same next hour, and a failing audit is what alerts on it.
        log.warning("maintenance_unscheduled_left_for_the_next_audit", extra={**queued, "error": str(exc)[:300]})
    if any(queued.values()):
        log.warning("maintenance_unscheduled_queued", extra=queued)
    return queued


async def _queued(
    settings: MaintenanceSettings, queue: TaskQueue, *, tables: dict[str, str], trashed: dict[str, trash.TrashRecord]
) -> AsyncIterator[Literal["tables", "checks", "trash"]]:
    """Queue what `tables` and `trashed` hold no task for, yielding the kind of each task the bus took.

    Raises:
        QueueUnavailableError: The bus refused a read or a publish, or, as its `QueueUnreachableError`, did not answer.
            What the bus took before was already yielded.
    """
    covered_tables = await queue.held("schedule", "table") | await queue.held("task", "table")
    covered_trash = await queue.held("schedule", "trash") | await queue.held("task", "trash")
    covered_checks = (await queue.held("schedule", "orphans") | await queue.held("task", "orphans")) if settings.orphan_check_enabled else set(tables)
    now = datetime.now(UTC)
    for uuid, location in tables.items():
        if uuid not in covered_tables and await queue.enqueue(Task(kind="table", uuid=uuid, location=location)):
            yield "tables"
        if uuid not in covered_checks:
            # Spread out, so losing the schedules stream does not start every table's check in one hour.
            jitter = timedelta(seconds=secrets.randbelow(int(FLOOR.total_seconds())))
            if await queue.schedule_first(Task(kind="orphans", uuid=uuid, location=location), now + jitter):
                yield "checks"
    for uuid, record in trashed.items():
        # The task of a released recoverable drop has nothing left to do and would be queued again every hour; the
        # purge reaches the record without one. What a destroying drop left is its task's to delete.
        if record.is_released and not record.is_residue:
            continue
        task = Task(kind="trash", uuid=uuid, location=record.location, trashed=record.kind)
        if uuid not in covered_trash and await queue.enqueue(task):
            yield "trash"


def _held_tables(settings: MaintenanceStore, rows: list[table_rows.TableRow]) -> dict[str, str]:
    """Each table's location URI by its uuid."""
    return {row.uuid: claimed_location(settings.resolved_control_root, row) for row in rows}
