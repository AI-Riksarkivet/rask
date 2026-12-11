"""Revoking authorization for objects the control plane no longer has ([[LH-061]]'s repair half).

**IT NEVER TOUCHES A BYTE, AND ENDS ONLY WHAT AN OBJECT THAT IS GONE LEFT BEHIND**: the grants of an object no
registry or index names, and for a ghost table or namespace what the catalog still kept under its uuid (its row, with
its protection and labels, its maintenance policy, its records), which the catalog's ghost door ends as the door that
removed the object would have. That bound is the whole reason this is safe to arm against a live estate. Owner ruling 2026-09-19
(`docs/adr/0066-four-rulings-on-the-lakehouse-s-unblocked-rows-owner-2026.md`) overturning the standing "No — not yet" deferral on a write-capable reconcile:
a repair pass over the drift report, dry-run by DEFAULT with deletion opt-in. `rebuild.py` is the
additive half; this is the half that can destroy something.

WHAT IT ACTS ON is one fact wearing four category names: **the object itself is gone.**
`ghost_projects`, `ghost_warehouses`, `ghost_tables` and `ghost_namespaces` are all
:class:`~maintenance.services.reconcile.GhostObject` — tuples on an FGA object no registry record or index
names — so revoking them removes nobody's access to anything: there is no door to open and no bytes
behind it. A ghost namespace is one a drop removed and whose revoke an outage cut short; a retry of the drop by name
is refused, since the name is gone, so this pass is what ends what the revoke left ([[LH-635]]). The catalog ends a
ghost namespace with every ghost beneath it its `child` edges name, each reported `beneath_a_ghost_namespace` and each
counted against `drift_repair_max_per_tick`, and keeps it while anything beneath it stands: a table in the trash, or one
a destroying cascade removed, keeps its row until the trash's release or the purge ends it, so a namespace above one is
kept, its reason among `kept_by_the_catalog`, until an audit after that. A table whose namespace is gone and whose row
stands is the release's or the purge's to end, not this pass's: the reason names it for an operator. A dry run plans the
objects the report found; the catalog judges each again when the pass is armed, and may keep one or end ghosts beneath it. Measured live 2026-09-20, `ghost_tables` alone stands at 1,033, residue of the warehouse
cascade [[LH-148]] fixed at source — a producer already closed, leaving a backlog nothing could clear.

WHAT IT REFUSES, BY NAME RATHER THAN BY OMISSION. `ungoverned_tables` is the INVERSE shape and the
reason this module has a refusal list at all: a real table, real bytes, no tuples. A pass that
"repaired drift" by acting on it would delete live data to close an authorization gap — the single
worst thing a cleaner can do. `unreachable_namespaces` and `unreferenced_projects` are real records, and
`orphan_buckets`/`orphaned_trash` are bytes whose deletion needs storage evidence this
pass does not gather. Each is REFUSED with a reason rather than silently skipped, so a reader can see
the pass considered it and declined, which is what distinguishes a bounded tool from an unfinished one.

THE REFUSALS ARE NOT A BACKLOG THIS MODULE WILL GROW INTO. The storage tier is a different kind of
work — it needs a listing, a floor and an age, and it can destroy something unrecoverable — so it is a
separate pass with its own evidence, not a flag on this one.

A REVOKE IS JUSTIFIED BY AN ABSENCE, SO ONLY A WHOLE LISTING JUSTIFIES ONE. Every category here is derived by
subtraction — a tuple whose id appears in no row — and each is subtracted from rows of the catalog's database (a
project's, a warehouse's, a table's, a namespace's) and from the namespaces the indexes record, each read whole or not at all: `_run_category` refuses a category whose
rows did not answer, so an outage produces no findings, and the report reads the rows after every transaction open
when the census was read has ended (`reconcile.load_sources`), so a create in flight is no ghost. The catalog judges
each object again against its rows before it revokes (`catalog.services.grant_reconcile.judging`), and a namespace
under a claim on its row, also against a create's filing on it, which this report does not read: a namespace whose
create is still being settled is kept there. The report's findings are candidates; the catalog is the judge.

THE TOMBSTONE SWEEP PROBES INSTEAD. That pass refuses unless the bytes are provably gone, so its decision rests on a
direct observation rather than on an absence from a listing. Here there is nothing to probe: an FGA object that does not
exist cannot be asked whether it exists.

OFF AND DRY-RUN BY DEFAULT. `drift_repair_dry_run` defaults TRUE, which is stricter than the trash
purge's default and deliberately so: the purge's targets are already-expired records on a maintained
root, while this writes to the authorization store, where a wrong revoke is felt by a person holding a
grant rather than by a reclaimer.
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


#: The report categories whose findings name an FGA object that no longer exists. Held as data rather
#: than branched in code so the refusal list below can be derived as "everything else that was found",
#: which is what keeps a NEW drift category from defaulting into being deletable.
_REVOCABLE: tuple[str, ...] = ("ghost_projects", "ghost_warehouses", "ghost_tables", "ghost_namespaces")

#: Why each non-revocable category is refused. Phrased as what the finding IS, because the reason a
#: pass must not delete it is a property of the object rather than of this module's scope.
_REFUSED: Final[frozendict[str, str]] = frozendict(
    {
        "absent_datasets": "a catalog RECORD whose location holds no bytes — the fix is a catalog write and it is a decision: the bytes may be restorable, and the record is the only thing that still says where they belonged",
        "unregistered_datasets": "a REAL dataset on storage that no catalog record names — the resolution is REGISTRATION, never deletion; deleting it would destroy live rows to close a bookkeeping gap",
        "ungoverned_tables": "a REAL table carrying no tuples — deleting it would destroy live data to close an authorization gap; it needs a grant, not a revoke",
        "unreachable_namespaces": "a real top-level namespace row on a root that does not serve its warehouse — the data under it is live and the resolution is a decision about where it belongs",
        "unreferenced_projects": "a real project record holding no tuples — it needs an admin grant, which is a decision a person makes (see `rebuild.py`)",
        "orphan_buckets": "storage nothing claims — deleting bytes needs a listing, a floor and an age this pass does not gather",
        "orphaned_trash": "a trash record naming an unmaintained root — it is the only remaining POINTER to those bytes, so dropping it strands them silently",
    }
)


#: What justifies an object the catalog revoked beneath a ghost namespace it was asked to revoke, judged a ghost itself
#: (``catalog.api.authz.object_grants.GhostEnding``).
BENEATH_A_GHOST: Final = "beneath_a_ghost_namespace"


class RevokedObject(BaseModel):
    """One object this pass would revoke, or revoked. NAMED, never counted — it is an authorization
    change, and which object lost how many grants is the entire audit trail."""

    fga_object: str
    #: How many tuples the report saw on it, so a reader can tell a stray edge from a whole tenant.
    tuples: int
    #: The drift category that justifies it, so the claim is checkable without this module.
    justified_by: str


class RepairReport(BaseModel):
    enabled: bool = False
    dry_run: bool = True
    revoked: list[RevokedObject] = Field(default_factory=list)
    #: Categories the report found and this pass declined, with why. Present even when empty-handed:
    #: "considered and refused" and "never looked" are different facts about a cleaner.
    refused: dict[str, str] = Field(default_factory=dict)
    #: Objects the catalog judged again and found a registry still naming, with why: their grants stay ([[XC-084]]).
    kept_by_the_catalog: list[Refused] = Field(default_factory=list)
    #: Eligible objects beyond `max_per_tick`, so a truncated pass cannot read as a complete one.
    capped: int = 0
    error: str | None = None


def _refused(fga_object: str, reason: str) -> Refused:
    kind, obj_id = named(fga_object)
    return Refused(kind=kind, id=obj_id, reason=reason)


def plan_repair(report: ReconcileReport) -> tuple[list[RevokedObject], dict[str, str]]:
    """The objects whose tuples are revocable, and the categories refused with their reason.

    SCOPED TO WHAT THE REPORT FOUND, never to a store scan: the justification for revoking is the
    report's own finding that no registry record names the object, so a second, independent read could
    revoke an object the report never classified.
    """
    planned: list[RevokedObject] = []
    refused = {name: why for name, why in _REFUSED.items() if getattr(report, name, None)}
    for category in _REVOCABLE:
        findings = getattr(report, category, []) or []
        if not findings:
            continue
        for finding in findings:
            planned.append(RevokedObject(fga_object=finding.fga_object, tuples=finding.tuples, justified_by=category))
    return planned, refused


async def repair_drift(settings: MaintenanceSettings, *, report: ReconcileReport) -> RepairReport:
    """Have the catalog revoke the tuples of every object the report found gone ([[XC-084]]).

    Maintenance holds no OpenFGA credential, so the revoke is the catalog's, which judges each object again on its own
    registries and keeps the grants of one a registry still names. Degrades rather than fails, the same contract
    `rebuild.py` carries: a door that refuses or cannot decide leaves `error` set and the tick continues, because a
    reconcile tick that 500s over a failed repair is worse than one reporting drift it could not clear — the report is
    what everything else is gated on.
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
    # What the catalog ended beneath a ghost namespace counts against the cap too, so every object the cap left, asked for
    # or beneath one, is capped.
    out.capped += len(answered.deferred)
    return out
