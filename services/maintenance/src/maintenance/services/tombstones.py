"""Ends the trash records of deleted warehouses once their bytes are proven gone. It deletes no bytes.

A trash record is the last pointer to the bytes it names. So each location is listed first, and a record is kept while
its location holds any object or cannot be read.
"""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from lakehouse.records.trash import TrashKind
from maintenance.services import drain
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned
from maintenance.services.outcomes import Failed, Refused


if TYPE_CHECKING:
    from maintenance.core.config import MaintenanceSettings
    from maintenance.services.reconcile import OrphanedTrash, ReconcileReport


log = logging.getLogger(__name__)

#: Counts the objects a trash record's table still holds; it raises when it cannot tell.
type Probe = Callable[[OrphanedTrash], int]


class Tombstone(BaseModel):
    """One trash record that was ended, or would be on a dry run."""

    id: str
    uuid: str
    kind: TrashKind
    location: str
    #: What the probe counted; always 0.
    probed_objects: int


class TombstoneReport(BaseModel):
    """What one run of the sweep ended or planned, and what it left."""

    enabled: bool = False
    dry_run: bool = True
    swept: list[Tombstone] = Field(default_factory=list)
    refused: list[Refused] = Field(default_factory=list)
    #: Records whose end failed. The next run asks again.
    failed: list[Failed] = Field(default_factory=list)
    #: Records past this run's cap, left for later runs.
    capped: int = 0


def plan_sweep(report: ReconcileReport, *, probe: Probe) -> tuple[list[Tombstone], list[Refused]]:
    """The report's orphaned trash records whose bytes are proven gone, and the others with why each is kept."""
    planned: list[Tombstone] = []
    refused: list[Refused] = []
    for finding in report.orphaned_trash or []:
        try:
            objects = probe(finding)
        except Exception as exc:  # noqa: BLE001 — a location that cannot be read keeps its record
            why = f"the location {finding.location!r} could not be read ({type(exc).__name__}), so nothing proves its bytes are gone"
            refused.append(Refused(kind=finding.kind, id=finding.id, uuid=finding.uuid, reason=why))
            continue
        if objects:
            why = (
                f"{finding.location!r} still holds {objects} object(s) — this record is the only remaining pointer to them, "
                "so removing it would strand them silently"
            )
            refused.append(Refused(kind=finding.kind, id=finding.id, uuid=finding.uuid, reason=why))
            continue
        planned.append(Tombstone(id=finding.id, uuid=finding.uuid, kind=finding.kind, location=finding.location, probed_objects=objects))
    return planned, refused


def sweep_tombstones(
    settings: MaintenanceSettings,
    *,
    report: ReconcileReport,
    probe: Probe,
    delete: Callable[[Tombstone], None],
) -> TombstoneReport:
    """End the trash records whose bytes are gone, or only plan it on a dry run. Never raises for one record's failure.

    Args:
        settings: The service's settings.
        report: The drift report of this run.
        probe: Counts what a record's table still holds.
        delete: Ends one record.
    """
    out = TombstoneReport(enabled=settings.tombstone_sweep_enabled, dry_run=settings.tombstone_sweep_dry_run)
    if not settings.tombstone_sweep_enabled:
        return out
    # Capped before the probe, which lists the store once a record.
    window = drain.window_of(report.checked_at, period_seconds=settings.audit_period_seconds)
    taken, out.capped = drain.share_of(report.orphaned_trash, cap=settings.tombstone_sweep_max_per_tick, window=window, name=lambda finding: finding.uuid)
    planned, out.refused = plan_sweep(report.model_copy(update={"orphaned_trash": taken}), probe=probe)
    if not planned or out.dry_run:
        out.swept = planned
        return out
    done: list[Tombstone] = []
    for target in planned:
        try:
            delete(target)
        except (MaintenanceDenied, TableNotGoverned) as exc:
            out.refused.append(Refused(kind=target.kind, id=target.id, uuid=target.uuid, reason=str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 — one record's failure must not stop the others
            log.warning("tombstone_sweep_failed", extra={"record": target.id, "uuid": target.uuid, "location": target.location, "error": str(exc)})
            out.failed.append(Failed(kind=target.kind, id=target.id, uuid=target.uuid, error=f"{type(exc).__name__}: {exc}"))
            continue
        done.append(target)
    out.swept = done
    return out
