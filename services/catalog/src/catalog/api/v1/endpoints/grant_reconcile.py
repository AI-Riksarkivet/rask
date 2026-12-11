"""The doors maintenance's drift reconciler reads and repairs the estate's grants through ([[LH-061]], [[XC-084]]): rask's
own operations, at ``/management/v1/grants``.

Maintenance holds no OpenFGA credential, since one could write any tuple (:mod:`catalog.services.grant_reconcile`). Its
drift report reads the store's grant census here, and its repair and rebuild ask the catalog to revoke the grants of an
object no registry names and to write a warehouse's tenancy edge its record justifies; the catalog judges each candidate
again on its own reads, and answers what it did and what it refused, with why. Every door asks ``can_reconcile_grants``
on the estate root, which only the ``reconciler`` role opens (the catalog's declaration grants it to maintenance's
ServiceAccount, ``lance.fgaEstateRoles``).

The router guard leaves these paths to their handlers (``rungs._RESOURCES`` names no ``grants``), so the gate is this
router's own dependency, as the decision door's is.
"""

from fastapi import APIRouter, Depends

from catalog.api.authz import decisions, door_gates, object_grants
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, FgaClientDep, SettingsDep
from catalog.services import grant_reconcile
from lakehouse.governed import fga_reads, fga_writes
from lakehouse.maintenance_doors import GhostRevokeRequest, GhostRevokeResponse, GrantCensusResponse, TenancyRebuildRequest, TenancyRebuildResponse
from lakehouse.records import warehouse_records


async def require_can_reconcile_grants(context: AuthzContextDep) -> None:
    """Every grant door's gate: the caller holds ``can_reconcile_grants`` on the estate root."""
    await door_gates.require_relation(context, relation="can_reconcile_grants", obj=context.settings.fga_root_object)


management_router = APIRouter(prefix="/management/v1/grants", tags=["grant-reconcile"], dependencies=[Depends(require_can_reconcile_grants)])


@management_router.get("/census")
async def grant_census(settings: SettingsDep, client: FgaClientDep) -> GrantCensusResponse:
    """Every object's grant count, by type, read whole from the store; the deployment's own objects left out.

    ``enabled`` is false when authorization is off in the catalog, which a drift report reads as nothing to check rather
    than as an estate holding no grants.
    """
    if (client := decisions.wired(settings, client)) is None:
        return GrantCensusResponse(enabled=False)
    counted = await fga_reads.census(client, deadline_seconds=settings.request_deadline_seconds, exclude=grant_reconcile.platform_objects(settings))
    return GrantCensusResponse(enabled=True, counts_by_type=counted.counts_by_type)


@management_router.post("/ghosts/revoke")
async def revoke_ghost_grants(*, body: GhostRevokeRequest, context: AuthzContextDep, database: DatabaseDep) -> GhostRevokeResponse:
    """Revoke every grant on each object no registry names, as a drift report found them.

    Each object is judged again on the catalog's own reads (a project or warehouse row, a table's row) and one any of them
    names is refused, not revoked: a table's row keeps its grants from the door that brings it into being until the table
    ends, its time in the trash included ([[LH-588]]).
    """
    answer = GhostRevokeResponse()
    for obj in dict.fromkeys(body.objects):
        if (reason := await grant_reconcile.ghost_refusal(database, context.settings, obj)) is not None:
            answer.refused[obj] = reason
            continue
        answer.revoked[obj] = await object_grants.revoke_ghost_object(context, obj)
    return answer


@management_router.post("/tenancy/rebuild")
async def rebuild_warehouse_tenancy(*, body: TenancyRebuildRequest, context: AuthzContextDep, database: DatabaseDep) -> TenancyRebuildResponse:
    """Write each warehouse's tenancy edge, ``project:<p> project warehouse:<id>``, as its row names it.

    A structural edge confers nothing on its own, so rebuilding it re-grants no one; a warehouse that does not stand is
    answered unjustified.
    """
    answer = TenancyRebuildResponse()
    edges: list[fga_writes.ClientTuple] = []
    asked = list(dict.fromkeys(body.warehouses))
    async with database.reading() as session:
        standing = {warehouse_id: await warehouse_records.get_warehouse(session, warehouse_id) for warehouse_id in asked}
    for warehouse_id in asked:
        match grant_reconcile.tenancy_edge(standing[warehouse_id], warehouse_id):
            case str() as reason:
                answer.unjustified[warehouse_id] = reason
            case edge:
                edges.append(edge)
    await object_grants.write_registry_edges(context, edges)
    answer.written = [f"{edge.user} {edge.relation} {edge.object}" for edge in edges]
    return answer
