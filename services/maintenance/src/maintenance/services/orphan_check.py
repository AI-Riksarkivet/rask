"""One table's orphan check: find the files no live version references, and delete the ones Lance never will (ADR 0238).

Lance's cleanup lists `_transactions` and `_deletions` only up to the earliest retained manifest, so a file written above
it, as a commit that lost its race leaves, stays for good. The check deletes such a file once the store's own clock puts
it past `MAINTENANCE_UNREFERENCED_GRACE_SECONDS`, unless the table's policy keeps its whole history or any file of the
scan is undecided.

The next check comes in a day while a stranded or undecided file is left or no manifest row names the table; at the
ceiling for a table the scan cannot judge or a bucket maintenance does not govern; and otherwise in twice the last
interval, up to the ceiling.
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
from lakehouse.table_paths import store_place
from maintenance.core.config import MaintenanceSettings, MaintenanceStore
from maintenance.core.metrics import OrphanCheckOutcome, record_orphan_check, record_orphans_removed
from maintenance.services.credentials import PassVends
from maintenance.services.naming import row_at
from maintenance.services.orphans import DatasetOrphanScan, OrphanFile, scan_dataset
from maintenance.services.plan import PlanContext, resolve_plan
from maintenance.services.queue_wire import ORPHAN_CHECK_FLOOR_HOURS, Task
from maintenance.services.table_pass import VEND_STOPS, governs, held_location, read_for


log = logging.getLogger(__name__)

#: The shortest interval between two checks of a table.
FLOOR: Final = timedelta(hours=ORPHAN_CHECK_FLOOR_HOURS)
#: The directories the check deletes from, by the scan's name for the kind of file each holds.
_DELETED_KINDS: Final = frozendict({"transactions": "_transactions", "deletions": "_deletions"})


class OrphanCheckIncompleteError(RuntimeError):
    """A read the check needs failed, so it decided nothing and must run again."""


class OrphanCheck(BaseModel):
    """What one table's check found, and in how long the table is next checked; `None` is never."""

    outcome: OrphanCheckOutcome
    next_check: timedelta | None
    #: How many unreferenced files this check deleted.
    removed: int = 0
    #: How many it left past their grace because the catalog gave it no credential for the table.
    withheld: int = 0
    #: The table's name, once the check has read it.
    table: str | None = None


def run_orphan_check(task: Task, settings: MaintenanceSettings, *, database: Database, now: datetime | None = None) -> OrphanCheck:
    """Check the table `task` names, log the result as one line and count it; blocking.

    Raises:
        OrphanCheckIncompleteError: A read the check needs failed; nothing was decided.
    """
    now = now or datetime.now(UTC)
    try:
        checked, found = _check(task, settings, database=database, now=now)
    except (OrphanCheckIncompleteError, StoreCredentialUnavailableError) as exc:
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
    checked, found = _decide(task, table=table, location=location, context=readings.context, settings=settings)
    return checked.model_copy(update={"table": table}), found


def _decide(task: Task, *, table: str, location: str, context: PlanContext, settings: MaintenanceSettings) -> tuple[OrphanCheck, DatasetOrphanScan]:
    """Scan the table at `location`, delete what is due, and say when to check it next."""
    options = settings.storage_options()
    ceiling = timedelta(days=settings.orphan_check_ceiling_days)
    found = _scan(location, settings)
    if found.excluded:
        return OrphanCheck(outcome="excluded", next_check=ceiling), found
    if not found.checked:
        try:
            declared_only = not objectfs.is_lance_dataset_root(store_place(location), options)
        except OSError as exc:
            raise OrphanCheckIncompleteError(f"whether a dataset lies at the location could not be read: {exc}") from exc
        if declared_only:
            return OrphanCheck(outcome="clean", next_check=_doubled(task, ceiling)), found
        raise OrphanCheckIncompleteError(found.reason or "the dataset could not be read")
    stranded = [orphan for orphan in found.orphans if orphan.reclaimable_by_lance is False]
    undecided = [orphan for orphan in found.orphans if orphan.reclaimable_by_lance is None]
    if not stranded and not undecided:
        return OrphanCheck(outcome="reclaimable" if found.orphans else "clean", next_check=_doubled(task, ceiling)), found
    if undecided or not resolve_plan(context).cleanup_enabled:
        return OrphanCheck(outcome="stranded", next_check=FLOOR), found
    removed, aged = _delete_aged(location, table=table, stranded=stranded, settings=settings)
    # Some stranded files are never deleted here: a staged manifest is the table's pass's to reclaim, and nothing deletes
    # a key outside Lance's directories. They keep the table on the shortest interval.
    if len(removed) < len(stranded):
        return OrphanCheck(outcome="stranded", next_check=FLOOR, removed=len(removed), withheld=aged - len(removed)), found
    return OrphanCheck(outcome="reclaimed", next_check=_doubled(task, ceiling), removed=len(removed)), found


def _delete_aged(location: str, *, table: str, stranded: list[OrphanFile], settings: MaintenanceSettings) -> tuple[list[str], int]:
    """Delete the `stranded` files of the deleted kinds that are past their grace.

    A file's age is the store's stamp against the store's clock, so a pod whose clock runs ahead deletes nothing an
    operation may still be writing (ADR 0179). Without a credential from the catalog nothing is deleted.

    Returns:
        The store paths deleted, and how many files were past their grace.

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
            listing = list_under_at(f"{store_place(location)}/{directory}", settings.storage_options())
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
        fs, prefix = fs_and_base(store_place(location), options)
    except OSError as exc:
        raise OrphanCheckIncompleteError(f"object storage could not be opened: {exc}") from exc
    return scan_dataset(fs, location, prefix=prefix, storage_options=options)


def _doubled(task: Task, ceiling: timedelta) -> timedelta:
    """Twice the interval this check was held at, never under the floor nor past the ceiling."""
    return min(max(2 * timedelta(hours=task.interval_hours), FLOOR), ceiling)


def _hours(interval: timedelta | None) -> int | None:
    return None if interval is None else int(interval.total_seconds() // 3600)


def _by_class(orphans: list[OrphanFile]) -> dict[str, dict[str, int]]:
    """Count and bytes by class: Lance will reclaim it, stranded for good, or undecided because Lance's floor was unreadable."""
    classes: dict[str, dict[str, int]] = {}
    for orphan in orphans:
        name = "undecided" if orphan.reclaimable_by_lance is None else ("lance_will_reclaim" if orphan.reclaimable_by_lance else "stranded")
        tally = classes.setdefault(name, {"files": 0, "bytes": 0})
        tally["files"] += 1
        tally["bytes"] += orphan.size_bytes
    return classes


def _described(task: Task, checked: OrphanCheck, found: DatasetOrphanScan | None) -> dict[str, object]:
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
