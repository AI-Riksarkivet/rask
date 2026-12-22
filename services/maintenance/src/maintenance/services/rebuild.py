"""Has the catalog write back the tuple that ties a warehouse to its project, where the drift report found it missing.

It deletes no tuple and grants nobody anything. A project that holds no tuples needs an admin, and its record cannot say
who: `created_by` stays the same after that person is removed as admin. So the project is reported for a person to grant.
Grants, owners and roles are not rebuilt, and the links of namespaces and tables are `repair`'s.
"""

import logging
from typing import TYPE_CHECKING

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from lakehouse.governed import fga_ids
from lakehouse.records.project_records import ProjectRecord
from lakehouse.records.warehouse_records import WarehouseRecord
from maintenance.services import drain
from maintenance.services.credentials import MaintenanceDenied, TableNotGoverned, UnsendableRequest, VendUndecided, rebuild_tenancy
from maintenance.services.outcomes import Refused


if TYPE_CHECKING:
    from maintenance.core.config import MaintenanceSettings
    from maintenance.services.reconcile import ReconcileReport, Sources

log = logging.getLogger(__name__)


class RebuiltTuple(BaseModel):
    """One tuple written, or planned on a dry run."""

    user: str
    relation: str
    object: str
    #: The row that justifies the tuple, as `<table>/<id>`.
    justified_by: str


class RebuildReport(BaseModel):
    """What one run of the rebuild wrote or planned, and what it left to a person."""

    enabled: bool = False
    dry_run: bool = True
    written: list[RebuiltTuple] = Field(default_factory=list)
    #: Records that justify no tuple, with why.
    unjustified: list[Refused] = Field(default_factory=list)
    #: Tuples past this run's cap, left for later runs.
    capped: int = 0
    error: str | None = None


def _needs_an_admin(record: ProjectRecord) -> str:
    """Why this project is reported and not repaired."""
    creator = record.created_by
    return (
        f"holds no tuples and needs an admin grant — a decision, not a repair. The record's `created_by` is {creator!r}; "
        "it records who CREATED the tenant, not who may administer it now, so this pass will not re-grant it."
        if creator
        else "holds no tuples and the record carries no `created_by`, so not even a candidate admin is recorded"
    )


def _warehouse_tenancy(record: WarehouseRecord) -> RebuiltTuple:
    """The tuple that ties a warehouse to its project.

    The relation is `project`. The model declares no `parent` on a warehouse, and OpenFGA refuses a whole write that names
    one.
    """
    return RebuiltTuple(
        user=fga_ids.project_object(record.project),
        relation="project",
        object=fga_ids.warehouse_object(record.id),
        justified_by=f"rask.warehouses/{record.id}",
    )


def plan_rebuild(report: ReconcileReport, sources: Sources) -> tuple[list[RebuiltTuple], list[Refused]]:
    """The tuples to write, and the projects left to a person.

    A tuple is planned for each warehouse the report found without its edge, and for each warehouse of a project it found
    without any tuple.
    """
    stranded = {finding.id for finding in report.unreferenced_projects}
    untenanted = {finding.id for finding in report.untenanted_warehouses}
    unjustified = [Refused(kind="project", id=record.id, reason=_needs_an_admin(record)) for record in sources.project_records or [] if record.id in stranded]

    planned = [_warehouse_tenancy(record) for record in sources.warehouse_records or [] if record.project in stranded or record.id in untenanted]
    return planned, unjustified


async def rebuild_tuples(settings: MaintenanceSettings, *, report: ReconcileReport, sources: Sources) -> RebuildReport:
    """Have the catalog write the planned tuples, or only plan them on a dry run.

    The catalog derives each tuple again from the warehouse's own record. When it refuses or does not answer, the report
    carries the error and nothing is raised.
    """
    out = RebuildReport(enabled=settings.tuple_rebuild_enabled, dry_run=settings.tuple_rebuild_dry_run)
    if not settings.tuple_rebuild_enabled:
        return out
    planned, out.unjustified = plan_rebuild(report, sources)
    window = drain.window_of(report.checked_at, period_seconds=settings.audit_period_seconds)
    planned, out.capped = drain.share_of(planned, cap=settings.tuple_rebuild_max_per_tick, window=window, name=lambda edge: edge.object)
    if not planned or out.dry_run:
        out.written = planned
        return out
    try:
        answered = await run_in_threadpool(rebuild_tenancy, settings, [edge.object.removeprefix("warehouse:") for edge in planned])
    except (MaintenanceDenied, TableNotGoverned, VendUndecided, UnsendableRequest) as exc:
        log.warning("tuple_rebuild_refused_by_the_catalog", extra={"error": str(exc), "planned": len(planned)})
        out.error = str(exc)
        return out
    out.written = [edge for edge in planned if f"{edge.user} {edge.relation} {edge.object}" in answered.written]
    out.unjustified += [Refused(kind="warehouse", id=warehouse, reason=why) for warehouse, why in answered.unjustified.items()]
    return out
