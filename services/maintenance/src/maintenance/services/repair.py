"""Has the catalog revoke the grants of objects that no longer exist, and end what it still keeps of them.

It deletes no bytes and acts only on the ghosts of the drift report. A finding is a candidate: the catalog judges each
object again on its own rows before it revokes anything. A ghost namespace is ended with the ghosts beneath it, and kept
while anything beneath it stands, such as a table in the trash.

Every other category of the report is refused with its reason (`_REFUSED`): those name real tables, real records or real
bytes, and acting on them would delete live data.
"""

import logging
from functools import partial
from typing import TYPE_CHECKING, Final

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from maintenance.services import drain
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned, UnsendableRequest, VendUndecided, revoke_ghosts
from maintenance.services.outcomes import Refused, named


if TYPE_CHECKING:
    from maintenance.core.config import MaintenanceSettings
    from maintenance.services.reconcile import ReconcileReport


log = logging.getLogger(__name__)


#: The report categories that name an object which is gone. A new category is not acted on until it is added here.
_REVOCABLE: tuple[str, ...] = ("ghost_projects", "ghost_warehouses", "ghost_tables", "ghost_namespaces")

#: Why each other category is never acted on.
_REFUSED: Final[frozendict[str, str]] = frozendict(
    {
        "absent_datasets": (
            "a catalog RECORD whose location holds no bytes — the fix is a catalog write and it is a decision: the bytes may be restorable, "
            "and the record is the only thing that still says where they belonged"
        ),
        "unregistered_datasets": (
            "a REAL dataset on storage that no catalog record names — the resolution is REGISTRATION, never deletion; "
            "deleting it would destroy live rows to close a bookkeeping gap"
        ),
        "ungoverned_tables": (
            "a REAL table carrying no tuples — deleting it would destroy live data to close an authorization gap; it needs a grant, not a revoke"
        ),
        "unreachable_namespaces": (
            "a real top-level namespace row on a root that does not serve its warehouse — the data under it is live "
            "and the resolution is a decision about where it belongs"
        ),
        "unreferenced_projects": "a real project record holding no tuples — it needs an admin grant, which is a decision a person makes (see `rebuild.py`)",
        "untenanted_warehouses": "a real warehouse that lost its edge to its project — the edge is written back, not revoked (see `rebuild.py`)",
        "orphan_buckets": "storage nothing claims — deleting bytes needs a listing, a floor and an age this pass does not gather",
        "orphaned_trash": "a trash record naming an unmaintained root — it is the only remaining POINTER to those bytes, so dropping it strands them silently",
    }
)


#: What justifies an object the catalog revoked beneath a ghost namespace it was asked about.
BENEATH_A_GHOST: Final = "beneath_a_ghost_namespace"


class RevokedObject(BaseModel):
    """One object whose grants were revoked, or would be on a dry run."""

    fga_object: str
    #: How many grants it held: as revoked, or as the report saw on a dry run.
    tuples: int
    #: The drift category that names it, or `BENEATH_A_GHOST`.
    justified_by: str


class RepairReport(BaseModel):
    """What one run of the repair revoked or planned, and what it left."""

    enabled: bool = False
    dry_run: bool = True
    revoked: list[RevokedObject] = Field(default_factory=list)
    #: Categories the report found and this pass never acts on, with why.
    refused: dict[str, str] = Field(default_factory=dict)
    #: Objects the catalog found still standing, with why. Their grants stay.
    kept_by_the_catalog: list[Refused] = Field(default_factory=list)
    #: Objects past this run's cap, left for later runs.
    capped: int = 0
    error: str | None = None


def _refused(fga_object: str, reason: str) -> Refused:
    kind, obj_id = named(fga_object)
    return Refused(kind=kind, id=obj_id, reason=reason)


def plan_repair(report: ReconcileReport) -> tuple[list[RevokedObject], dict[str, str]]:
    """The objects the report found gone, and each other category it found something in with why that is left alone."""
    planned: list[RevokedObject] = []
    refused = {name: why for name, why in _REFUSED.items() if getattr(report, name, None)}
    for category in _REVOCABLE:
        planned.extend(RevokedObject(fga_object=finding.fga_object, tuples=finding.tuples, justified_by=category) for finding in getattr(report, category, []))
    return planned, refused


async def repair_drift(settings: MaintenanceSettings, *, report: ReconcileReport) -> RepairReport:
    """Have the catalog revoke the grants of the objects the report found gone, or only plan it on a dry run.

    When the catalog refuses or does not answer, the report carries the error and nothing is raised.
    """
    if not settings.drift_repair_enabled:
        return RepairReport(enabled=False, dry_run=settings.drift_repair_dry_run)
    planned, refused = plan_repair(report)
    out = RepairReport(enabled=True, dry_run=settings.drift_repair_dry_run, refused=refused)
    window = drain.window_of(report.checked_at, period_seconds=settings.audit_period_seconds)
    planned, out.capped = drain.share_of(planned, cap=settings.drift_repair_max_per_tick, window=window, name=lambda target: target.fga_object)
    if out.dry_run or not planned:
        out.revoked = planned
        return out
    try:
        answered = await run_in_threadpool(
            partial(revoke_ghosts, settings, [target.fga_object for target in planned], limit=settings.drift_repair_max_per_tick)
        )
    except (MaintenanceDenied, TableNotGoverned, VendUndecided, UnsendableRequest) as exc:
        log.warning("drift_repair_refused_by_the_catalog", extra={"objects": len(planned), "error": str(exc)})
        out.error = str(exc)
        return out
    out.revoked = [target.model_copy(update={"tuples": answered.revoked[target.fga_object]}) for target in planned if target.fga_object in answered.revoked]
    asked = {target.fga_object for target in planned}
    out.revoked += [RevokedObject(fga_object=obj, tuples=count, justified_by=BENEATH_A_GHOST) for obj, count in answered.revoked.items() if obj not in asked]
    out.kept_by_the_catalog = [_refused(fga_object, why) for fga_object, why in answered.refused.items()]
    # Ghosts beneath a namespace count against the cap too, so the catalog may leave some for a later run.
    out.capped += len(answered.deferred)
    return out
