"""Has the catalog revoke the grants of objects that no longer exist, and write back the lost links of those that do.

It deletes no bytes and grants nothing. A finding is a candidate: the catalog judges each object again on its own rows
before it changes anything. A ghost namespace is ended with the ghosts beneath it, and kept while anything beneath it
stands, such as a table in the trash. A table or namespace that lost the link to its container gets that link alone, a table
that lost every tuple included: a grant that was made on it stays lost. One linked to another container is not asked for,
since the catalog never writes a second link.

Every other category of the report is refused with its reason (`_REFUSED`): those name real tables, real records or real
bytes, and acting on them would delete live data.
"""

import logging
from functools import partial
from typing import TYPE_CHECKING, Final

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from maintenance.services import drain
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned, UnsendableRequest, VendUndecided, rebuild_links, revoke_ghosts
from maintenance.services.outcomes import Refused, named


if TYPE_CHECKING:
    from maintenance.core.config import MaintenanceSettings
    from maintenance.services.reconcile import ReconcileReport


log = logging.getLogger(__name__)


#: The report categories that name an object which is gone. A new category is not acted on until it is added here.
_REVOCABLE: tuple[str, ...] = ("ghost_projects", "ghost_warehouses", "ghost_tables", "ghost_namespaces")
#: The categories whose objects stand and get their link back (`plan_links`).
_RELINKED: tuple[str, ...] = ("unlinked_objects", "ungoverned_tables")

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


class LinkedObject(BaseModel):
    """One object whose link to its container was written, or would be on a dry run."""

    fga_object: str
    #: The tuples of the link that were missing, each `<user> <relation> <object>`.
    written: list[str]


class RepairReport(BaseModel):
    """What one run of the repair revoked, linked or planned, and what it left."""

    enabled: bool = False
    dry_run: bool = True
    revoked: list[RevokedObject] = Field(default_factory=list)
    linked: list[LinkedObject] = Field(default_factory=list)
    #: Categories the report found and this pass never acts on, with why.
    refused: dict[str, str] = Field(default_factory=dict)
    #: Objects the catalog left as they are, with why: a ghost that still stands, or a link it does not write.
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


def plan_links(report: ReconcileReport) -> list[LinkedObject]:
    """The objects whose lost link the catalog can write back, each with the tuples it lacks."""
    unlinked = [(finding.fga_object, finding.container, finding.missing) for finding in report.unlinked_objects if not finding.linked_elsewhere]
    ungoverned = [
        (finding.fga_object, finding.container, finding.missing)
        for finding in report.ungoverned_tables
        if finding.fga_object is not None and finding.container is not None
    ]
    planned: list[LinkedObject] = []
    for obj, container, missing in [*unlinked, *ungoverned]:
        edges = {"parent": f"{container} parent {obj}", "child": f"{obj} child {container}"}
        planned.append(LinkedObject(fga_object=obj, written=[edges[half] for half in missing]))
    return planned


async def repair_drift(settings: MaintenanceSettings, *, report: ReconcileReport) -> RepairReport:
    """Have the catalog revoke the grants of the objects the report found gone and link those it found unlinked.

    On a dry run it only plans. When the catalog refuses or does not answer, the report carries the error and nothing is
    raised.
    """
    if not settings.drift_repair_enabled:
        return RepairReport(enabled=False, dry_run=settings.drift_repair_dry_run)
    planned, refused = plan_repair(report)
    unlinked = plan_links(report)
    out = RepairReport(enabled=True, dry_run=settings.drift_repair_dry_run, refused=refused)
    window = drain.window_of(report.checked_at, period_seconds=settings.audit_period_seconds)
    # One cap covers both, as the setting says.
    candidates = [*(ghost.fga_object for ghost in planned), *(link.fga_object for link in unlinked)]
    taken, out.capped = drain.share_of(candidates, cap=settings.drift_repair_max_per_tick, window=window, name=str)
    share = set(taken)
    planned = [ghost for ghost in planned if ghost.fga_object in share]
    unlinked = [link for link in unlinked if link.fga_object in share]
    if out.dry_run:
        out.revoked, out.linked = planned, unlinked
        return out
    if planned:
        await _revoke(settings, planned, out, limit=settings.drift_repair_max_per_tick - len(unlinked))
    if unlinked:
        await _link(settings, unlinked, out)
    return out


async def _link(settings: MaintenanceSettings, unlinked: list[LinkedObject], out: RepairReport) -> None:
    """Ask for the links of `unlinked`, and note on `out` what was written and what was left."""
    try:
        answered = await run_in_threadpool(rebuild_links, settings, [link.fga_object for link in unlinked])
    except (MaintenanceDenied, TableNotGoverned, VendUndecided, UnsendableRequest) as exc:
        log.warning("link_repair_refused_by_the_catalog", extra={"objects": len(unlinked), "error": str(exc)})
        out.error = str(exc) if out.error is None else f"{out.error}; {exc}"
        return
    out.linked = [LinkedObject(fga_object=fga_object, written=written) for fga_object, written in answered.written.items()]
    out.kept_by_the_catalog += [_refused(fga_object, why) for fga_object, why in answered.refused.items()]


async def _revoke(settings: MaintenanceSettings, planned: list[RevokedObject], out: RepairReport, *, limit: int) -> None:
    """Ask for the end of the ghosts `planned`, and note on `out` what was revoked and what was left."""
    try:
        answered = await run_in_threadpool(partial(revoke_ghosts, settings, [target.fga_object for target in planned], limit=limit))
    except (MaintenanceDenied, TableNotGoverned, VendUndecided, UnsendableRequest) as exc:
        log.warning("drift_repair_refused_by_the_catalog", extra={"objects": len(planned), "error": str(exc)})
        out.error = str(exc)
        return
    out.revoked = [target.model_copy(update={"tuples": answered.revoked[target.fga_object]}) for target in planned if target.fga_object in answered.revoked]
    asked = {target.fga_object for target in planned}
    out.revoked += [RevokedObject(fga_object=obj, tuples=count, justified_by=BENEATH_A_GHOST) for obj, count in answered.revoked.items() if obj not in asked]
    out.kept_by_the_catalog = [_refused(fga_object, why) for fga_object, why in answered.refused.items()]
    # Ghosts beneath a namespace count against the cap too, so the catalog may leave some for a later run.
    out.capped += len(answered.deferred)
