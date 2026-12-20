"""One table's orphan check, run for the ``orphans`` task the work queue hands one replica (owner, 2026-11-09/10).

Each table's check is a task of its own (``maintenance.task.orphans.<uuid>``), held on a schedule of its own, and takes
its table's claim, so it never runs beside the table's pass or another check of it (:func:`maintenance.services
.queue_worker._claim_key`). What it costs is the table's: the keyed reads a table's pass makes, then one scan of its main dataset
(:func:`maintenance.services.orphans.scan_dataset`), never an estate-wide listing. The check:

1. **Applies the table pass's own guards before touching anything** (:func:`maintenance.services.table_pass
   .run_table_pass`): the location's claim still records the task's uuid, the table is not in the trash, its bucket is
   one maintenance governs, and a ``__manifest`` row names it. A table gone or in the trash is checked no more; its
   bytes are the trash's, and nothing in them changes what the purge deletes.
2. **Scans the table's main dataset** for files no live version references, with an age cut: a file the store cannot
   place before the scan began reading is no finding.
3. **Deletes the stranded transaction and deletion files past their grace** ([[LH-642]]): the two kinds
   ``cleanup_old_versions`` lists only up to the earliest retained manifest, so one written above it, as a commit that
   lost its race leaves one, is never Lance's to delete. A file is deleted once the store's own clock puts it
   ``MAINTENANCE_UNREFERENCED_GRACE_SECONDS`` old, under the table's maintain-tier vend, and only when the table's
   policy cleans its history at all and no file of the scan is undecided.
4. **Says when it next runs.** F is a day, C ``MAINTENANCE_ORPHAN_CHECK_CEILING_DAYS``, I the interval this check was
   held at: a stranded or undecided file left -> F; a check that finds nothing, only files Lance reclaims itself, or
   deletes every stranded file it found -> min(2I, C); an excluded table (a branch, MemWAL, an unsupported flag, files
   through a base, a history or a file count past the scan's ceilings) or a bucket maintenance does not govern -> C; a
   table no ``__manifest`` row names -> F; a read that fails raises, so the worker delivers the check again.

Tables with branches, MemWAL, unsupported flags or files through a base stay unchecked (excluded): the scan subtracts
the main branch's references from a listing, which those layouts break.

Blocking S3/Lance work; the worker runs :func:`run_orphan_check` in the threadpool.
"""

import logging
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Final

from lance_namespace import LanceNamespaceError
from pydantic import BaseModel

from lakehouse.database import Database
from lakehouse.storage import objectfs
from lakehouse.storage.credential import StoreCredentialUnavailableError
from lakehouse.storage.errors import StorageError
from lakehouse.storage.objectfs import fs_and_base
from lakehouse.storage.stored_objects import DELETE_BATCH, delete_objects, list_under_at
from maintenance.core.config import MaintenanceSettings, MaintenanceStore
from maintenance.core.metrics import OrphanCheckOutcome, record_orphan_check, record_orphans_removed
from maintenance.services.credentials import PassVends
from maintenance.services.naming import PolicyOwners, row_at
from maintenance.services.orphans import DatasetOrphanScan, OrphanFile, scan_dataset
from maintenance.services.plan import PlanContext, resolve_plan
from maintenance.services.queue_wire import ORPHAN_CHECK_FLOOR_HOURS, Task
from maintenance.services.table_pass import VEND_STOPS, governs, held_location, read_for


log = logging.getLogger(__name__)

#: The shortest interval between two checks of a table (owner, 2026-11-09: fixed at a day).
FLOOR: Final = timedelta(hours=ORPHAN_CHECK_FLOOR_HOURS)
#: The table directories whose unreferenced files the check deletes, by the kind the scan names a file in each: the
#: two ``cleanup_old_versions`` lists only up to its earliest retained manifest (:mod:`maintenance.services.orphans`).
_DELETED_KINDS: Final = frozendict({"transactions": "_transactions", "deletions": "_deletions"})


class OrphanCheckIncompleteError(RuntimeError):
    """A read the check needs failed, so it decided nothing: the worker delivers the check again."""


class OrphanCheck(BaseModel):
    """What one table's check found, and when the table is next checked (``None``: no more)."""

    outcome: OrphanCheckOutcome
    next_check: timedelta | None
    #: The unreferenced files this check deleted.
    removed: int = 0
    #: The unreferenced files past their grace this check could not delete: the catalog withheld the table's vend.
    withheld: int = 0
    #: The table as ``__manifest`` names it, for a check that got as far as reading its name.
    table: str | None = None


def run_orphan_check(task: Task, settings: MaintenanceSettings, *, database: Database, now: datetime | None = None) -> OrphanCheck:
    """One table's check (the module docstring has the rule), logged as one line and counted.

    Raises:
        OrphanCheckIncompleteError: A read the check needs failed; nothing was decided.
    """
    now = now or datetime.now(UTC)
    try:
        checked, found = _check(task, settings, database=database, now=now)
    except (OrphanCheckIncompleteError, StoreCredentialUnavailableError) as exc:
        # A store session that lapsed decides nothing either, at whichever read of the check it is found.
        record_orphan_check(outcome="incomplete", withheld=0)
        log.warning("maintenance_orphan_check", extra={"uuid": task.uuid, "location": task.location, "outcome": "incomplete", "reason": str(exc)})
        if isinstance(exc, OrphanCheckIncompleteError):
            raise
        raise OrphanCheckIncompleteError(f"the store's credential could not be read: {exc}") from exc
    record_orphan_check(outcome=checked.outcome, withheld=checked.withheld)
    log.info("maintenance_orphan_check", extra={**_described(task, checked, found), "next_check_hours": _hours(checked.next_check)})
    return checked


def _check(task: Task, settings: MaintenanceSettings, *, database: Database, now: datetime) -> tuple[OrphanCheck, DatasetOrphanScan | None]:
    ceiling = timedelta(days=settings.orphan_check_ceiling_days)
    if not settings.orphan_check_enabled:
        return OrphanCheck(outcome="disabled", next_check=None), None
    try:
        held = row_at(database, task.location)
    except LanceNamespaceError as exc:
        # The catalog's database not answering decides nothing about the table.
        raise OrphanCheckIncompleteError(f"the table's row could not be read: {exc}") from exc
    if held is None or held.uuid != task.uuid:
        return OrphanCheck(outcome="gone", next_check=None), None
    if held.dropped:
        return OrphanCheck(outcome="trashed", next_check=None), None
    governed = governs(task.location, warehouse=held.segments[0], settings=settings, database=database)
    if governed is None:
        raise OrphanCheckIncompleteError("the table's warehouse could not be read")
    if not governed:
        return OrphanCheck(outcome="ungoverned", next_check=ceiling), None
    readings = read_for(task.location, held, settings, database=database, now=now)
    if readings is None:
        raise OrphanCheckIncompleteError("the table's __manifest rows or its policy could not be read")
    location = held_location(task.location)
    table = readings.table_ids.table_of(location)
    if table is None or table != held.name or readings.owners is None:
        return OrphanCheck(outcome="unnamed", next_check=FLOOR), None
    checked, found = _decide(task, table=table, location=location, context=readings.context, owners=readings.owners, settings=settings)
    return checked.model_copy(update={"table": table}), found


def _decide(
    task: Task, *, table: str, location: str, context: PlanContext, owners: PolicyOwners, settings: MaintenanceSettings
) -> tuple[OrphanCheck, DatasetOrphanScan]:
    """Scan the table ``__manifest`` names ``table`` at ``location`` and decide on what the scan found."""
    options = settings.storage_options()
    ceiling = timedelta(days=settings.orphan_check_ceiling_days)
    found = _scan(location, settings)
    if found.excluded:
        return OrphanCheck(outcome="excluded", next_check=ceiling), found
    if not found.checked:
        try:
            declared_only = not objectfs.is_lance_dataset_root(location, options)
        except OSError as exc:
            raise OrphanCheckIncompleteError(f"whether a dataset lies at the location could not be read: {exc}") from exc
        if declared_only:
            return OrphanCheck(outcome="clean", next_check=_doubled(task, ceiling)), found
        raise OrphanCheckIncompleteError(found.reason or "the dataset could not be read")
    stranded = [orphan for orphan in found.orphans if orphan.reclaimable_by_lance is False]
    undecided = [orphan for orphan in found.orphans if orphan.reclaimable_by_lance is None]
    if not stranded and not undecided:
        return OrphanCheck(outcome="reclaimable" if found.orphans else "clean", next_check=_doubled(task, ceiling)), found
    if undecided or not resolve_plan(location, context=context, owners=owners).cleanup_enabled:
        return OrphanCheck(outcome="stranded", next_check=FLOOR), found
    removed, aged = _delete_aged(location, table=table, stranded=stranded, settings=settings)
    # A stranded file this check never deletes holds the floor too: a staged manifest is the table's pass's to reclaim
    # (`expiry`'s staged grace), and a key outside Lance's directories is nobody's, counted as stranded in this check's log line.
    if len(removed) < len(stranded):
        return OrphanCheck(outcome="stranded", next_check=FLOOR, removed=len(removed), withheld=aged - len(removed)), found
    return OrphanCheck(outcome="reclaimed", next_check=_doubled(task, ceiling), removed=len(removed)), found


def _delete_aged(location: str, *, table: str, stranded: list[OrphanFile], settings: MaintenanceSettings) -> tuple[list[str], int]:
    """Delete each of ``stranded`` in a directory :data:`_DELETED_KINDS` names that the store's clock puts past
    ``MAINTENANCE_UNREFERENCED_GRACE_SECONDS``, under the table's maintain-tier vend; return the store paths deleted, and
    how many were past their grace.

    The age is read off a listing of the directory, the store's stamp against the store's clock at the listing (ADR
    0179), so a pod whose clock runs ahead deletes nothing an operation may still be writing. A vend the catalog does not
    hand over deletes nothing, and the files wait for the next check.

    Raises:
        OrphanCheckIncompleteError: The store did not answer the listing or the delete.
    """
    wanted = {orphan.path for orphan in stranded if orphan.kind in _DELETED_KINDS}
    if not wanted:
        return [], 0
    grace = timedelta(seconds=settings.unreferenced_grace_seconds)
    aged: list[str] = []
    try:
        for directory in sorted({_DELETED_KINDS[orphan.kind] for orphan in stranded if orphan.kind in _DELETED_KINDS}):
            listing = list_under_at(f"{location.rstrip('/')}/{directory}", settings.storage_options())
            for listed in listing.objects:
                relative = f"{directory}/{listed.path.rsplit(f'/{directory}/', 1)[-1]}"
                if relative in wanted and listed.modified + grace <= listing.at:
                    aged.append(listed.path)
        if not aged:
            return [], 0
        try:
            vend = PassVends().write_options_for(location, settings, table_id=table)
        except VEND_STOPS as exc:
            log.warning(
                "maintenance_unreferenced_not_deleted",
                extra={"table": table, "location": location, "files": len(aged), "error": f"{type(exc).__name__}: {exc}"[:300]},
            )
            return [], len(aged)
        for batch in batched(aged, DELETE_BATCH, strict=False):
            delete_objects(location, vend, list(batch))
            record_orphans_removed(len(batch))
    except StorageError as exc:
        raise OrphanCheckIncompleteError(f"the table's unreferenced files could not be listed or deleted: {exc}") from exc
    log.warning("maintenance_unreferenced_deleted", extra={"table": table, "location": location, "files": aged})
    return aged, len(aged)


def _scan(location: str, settings: MaintenanceStore) -> DatasetOrphanScan:
    options = settings.storage_options()
    try:
        fs, prefix = fs_and_base(location, options)
    except OSError as exc:
        raise OrphanCheckIncompleteError(f"object storage could not be opened: {exc}") from exc
    return scan_dataset(fs, location, prefix=prefix, storage_options=options)


def _doubled(task: Task, ceiling: timedelta) -> timedelta:
    """Twice the interval this check was held at, never under the floor nor past the ceiling."""
    return min(max(2 * timedelta(hours=task.interval_hours), FLOOR), ceiling)


def _hours(interval: timedelta | None) -> int | None:
    return None if interval is None else int(interval.total_seconds() // 3600)


def _by_class(orphans: list[OrphanFile]) -> dict[str, dict[str, int]]:
    """Counts and bytes of the orphans by class: Lance reclaims them itself, they are stranded above Lance's listing
    floor, or the floor could not be read."""
    classes: dict[str, dict[str, int]] = {}
    for orphan in orphans:
        name = "undecided" if orphan.reclaimable_by_lance is None else ("lance_will_reclaim" if orphan.reclaimable_by_lance else "stranded")
        tally = classes.setdefault(name, {"files": 0, "bytes": 0})
        tally["files"] += 1
        tally["bytes"] += orphan.size_bytes
    return classes


def _described(task: Task, checked: OrphanCheck, found: DatasetOrphanScan | None) -> dict[str, object]:
    """The check's one log line: the table, what it found by class, why a table was excluded, and what it decided."""
    return {
        "uuid": task.uuid,
        "table": checked.table,
        "location": task.location,
        "outcome": checked.outcome,
        "orphans": _by_class(found.orphans) if found is not None else {},
        "reason": found.reason if found is not None and not found.checked else None,
        "interval_hours": task.interval_hours,
        "removed": checked.removed,
        "withheld": checked.withheld,
    }
