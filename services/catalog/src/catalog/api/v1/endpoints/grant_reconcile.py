"""The endpoints maintenance finds and repairs drift between the grants and the registries through.

Maintenance holds no OpenFGA credential, which could write any tuple, so the catalog judges each candidate again on its
own reads before it writes. The router guard does not cover these paths; this router's own dependency authorizes them.
"""

from fastapi import APIRouter, Depends

from catalog.api.authz import decisions, door_gates, link_repair, object_grants
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, FgaClientDep, ResolverDep, SettingsDep
from catalog.services import grant_reconcile
from lakehouse.governed import fga_reads, fga_writes
from lakehouse.maintenance_doors import (
    GhostRevokeRequest,
    GhostRevokeResponse,
    GrantCensusResponse,
    LinkRebuildRequest,
    LinkRebuildResponse,
    TenancyRebuildRequest,
    TenancyRebuildResponse,
)
from lakehouse.records import warehouse_records


async def require_can_reconcile_grants(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_reconcile_grants` on the estate root."""
    await door_gates.require_relation(context, relation="can_reconcile_grants", obj=context.settings.fga_root_object)


management_router = APIRouter(prefix="/management/v1/grants", tags=["grant-reconcile"], dependencies=[Depends(require_can_reconcile_grants)])


@management_router.get("/census")
async def get_grant_census(settings: SettingsDep, client: FgaClientDep) -> GrantCensusResponse:
    """How many grants each object holds, by object type, the deployment's own root objects left out.

    `parents` and `named_by` are the two halves of the link between each table, namespace or warehouse and its container.
    A project's `child` tuples give nobody a right and are left out of its count.

    The count is whole: grants that cannot all be read within the request deadline (300 s by default) are answered 503
    (code 17). `enabled` is false when the catalog runs with authorization off, and nothing was counted. Asks
    `can_reconcile_grants` on the estate root.
    """
    if (client := decisions.wired(settings, client)) is None:
        return GrantCensusResponse(enabled=False)
    counted = await fga_reads.census(client, deadline_seconds=settings.request_deadline_seconds, exclude=grant_reconcile.platform_objects(settings))
    return GrantCensusResponse(
        enabled=True,
        counts_by_type=counted.counts_by_type,
        parents=counted.parents,
        named_by=counted.named_by,
    )


@management_router.post("/ghosts/revoke")
async def revoke_ghost_grants(*, body: GhostRevokeRequest, context: AuthzContextDep, database: DatabaseDep) -> GhostRevokeResponse:
    """Revoke every grant on each object that no longer exists, and delete whatever else the catalog keeps under it.

    The catalog judges each object again. One that still exists, a dropped one in the trash included, is answered in
    `refused` with the reason and keeps its grants, and so is a table or namespace whose id is not a lower-case,
    hyphenated uuid. A namespace is ended together with everything beneath it, each object answered in `revoked`, and is
    refused while anything beneath it still exists.

    `limit` bounds how many objects one request ends, those beneath a named namespace included. What it leaves is
    answered in `deferred`; ask for those again. While the request runs, a recoverable drop of a namespace it names, and
    a change of that namespace's labels, answer 409 (code 14); if the request is cut short, that lasts about 15 minutes
    more. Asks `can_reconcile_grants` on the estate root.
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
    """Write the link between each named warehouse and the project it belongs to.

    The link is `project:<p> project warehouse:<id>` and `warehouse:<id> child project:<p>`. Both are written, whichever
    was missing. A warehouse that does not exist is answered in `unjustified` with the reason. Asks
    `can_reconcile_grants` on the estate root.
    """
    answer = TenancyRebuildResponse()
    edges: list[fga_writes.ClientTuple] = []
    asked = list(dict.fromkeys(body.warehouses))
    async with database.reading() as session:
        standing = {warehouse_id: await warehouse_records.get_warehouse(session, warehouse_id) for warehouse_id in asked}
    for warehouse_id in asked:
        match grant_reconcile.tenancy_link(standing[warehouse_id], warehouse_id):
            case str() as reason:
                answer.unjustified[warehouse_id] = reason
            case link:
                edges.extend(link)
    await object_grants.write_registry_edges(context, edges)
    answer.written = [f"{edge.user} {edge.relation} {edge.object}" for edge in edges]
    return answer


@management_router.post("/links/rebuild")
async def rebuild_container_links(*, body: LinkRebuildRequest, context: AuthzContextDep, resolver: ResolverDep, database: DatabaseDep) -> LinkRebuildResponse:
    """Write back the link between each named table or namespace and its container, and never a grant.

    The link is `<container> parent <object>` and `<object> child <container>`. The container is the namespace or warehouse
    that the object's own name says. Only the missing tuples are written, and `written` names them.

    The catalog judges each object again as it writes. One that is gone, in the trash or being changed is answered in
    `refused` with the reason, and so is one whose link stands or whose `parent` tuple names another container. While the
    request runs, a recoverable drop of a namespace it names, and a change of that namespace's labels, answer 409 (code
    14); if the request is cut short, that lasts about 15 minutes more. Asks `can_reconcile_grants` on the estate root.
    """
    return await link_repair.rebuild_links(context, body.objects, resolver=resolver, database=database)
