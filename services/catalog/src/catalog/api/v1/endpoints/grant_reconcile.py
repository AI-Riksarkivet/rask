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

    The store is read page by page within the catalog's request deadline (``LANCE_REQUEST_DEADLINE_SECONDS``, 300 s by
    default; a page of 100 tuples took 5.5 ms on the development store, measured 2026-12-11). A store not read to its last
    page within it is answered 503 (code 17) and logged ``openfga_census_deadline_passed``, never counted in part.

    ``enabled`` is false when authorization is off in the catalog, which a drift report reads as nothing to check rather
    than as an estate holding no grants.
    """
    if (client := decisions.wired(settings, client)) is None:
        return GrantCensusResponse(enabled=False)
    counted = await fga_reads.census(client, deadline_seconds=settings.request_deadline_seconds, exclude=grant_reconcile.platform_objects(settings))
    return GrantCensusResponse(enabled=True, counts_by_type=counted.counts_by_type)


@management_router.post("/ghosts/revoke")
async def revoke_ghost_grants(*, body: GhostRevokeRequest, context: AuthzContextDep, database: DatabaseDep) -> GhostRevokeResponse:
    """Revoke every grant on each object no registry or index names, as a drift report found them.

    Each object is judged again on the catalog's own reads and one any of them names is refused, not revoked: a project's
    or warehouse's row; a table's row, which keeps its grants from the door that brings it into being until the table
    ends, its time in the trash included ([[LH-588]]); and a namespace under a claim on its row ([[LH-635]],
    ``grant_reconcile.namespace_refusals``): the claim lands only on a row neither in the trash nor owing a step, then a
    create's filing not yet settled and the index of every root the catalog serves are read. While the claim stands, a
    recoverable drop of the namespace and a label's attach or removal on it answer 409 (code 14), and a retry lands once
    the claim is withdrawn: by this request as it answers, or, for a request that stopped first, by the catalog's timer
    once the claim is older than the request lease (15 minutes). A table or namespace whose id is not a uuid spelled as the catalog
    mints them (lower-case, hyphenated) is refused with that reason and never ended: it names no object the catalog
    governs, while its canonical spelling may name a live one.

    A ghost table or namespace is ended as a door ends what it removes (``object_grants.GhostEnding``): what the catalog
    keeps under its uuid (its row, with its protection and labels, its maintenance policy, its records), then its grants.
    A ghost namespace's ending begins by deleting its row only where this request's claim still holds it, and its edge
    on a standing parent is cut with that row locked: a claim the catalog's timer withdrew past the lease ends nothing,
    and what it would have ended is answered in ``deferred``.
    A ghost namespace is ended with every ghost its ``child`` edges name, each answered among ``revoked``, and kept while
    one of them stands: a table beneath it whose row stands until the trash's release or the purge ends it keeps the
    namespace, refused with that reason, until an audit after that finds nothing standing below.

    The namespaces asked for are walked by their ``child`` edges first, reading at most ``limit`` namespaces, and every
    object asked for or walked is then judged on one claim and one reading of the filings and the indexes. ``limit``
    bounds how many objects the request ends, those beneath a namespace asked for included; every object it leaves, asked
    for or beneath one, is answered in ``deferred``, for the next request.
    """
    asked = list(dict.fromkeys(body.objects))
    trees = await object_grants.read_ghost_trees(context, [obj for obj in asked if obj.startswith("namespace:")], limit=body.limit)
    answer = GhostRevokeResponse()
    async with grant_reconcile.judging(database, context.settings, list(dict.fromkeys([*asked, *trees.named()]))) as judgement:
        ending = object_grants.GhostEnding(context, database, trees=trees, judgement=judgement, limit=body.limit)
        await ending.end(asked)
    for obj in asked:
        if obj in ending.revoked or obj in ending.deferred:
            continue
        answer.refused[obj] = judgement.refusals[obj] or ending.kept[obj]
    answer.revoked = ending.revoked
    answer.deferred = sorted(ending.deferred)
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
