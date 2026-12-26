"""The endpoints that review, simulate, grant and revoke access, and tell a caller its own permissions.

An OpenFGA outage is a 503 on every one of them: an empty or partial answer would read as "nobody has access". The
router's guard covers the table, namespace and classification paths alone, so a route on any other router here must check
its own caller, or it is open to everybody signed in.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from functools import lru_cache, partial
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, Query, Request
from lance_namespace import (
    InvalidInputError,
    NamespaceNotFoundError,
    ServiceUnavailableError,
    TableNotFoundError,
    UnauthenticatedError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, SkipValidation

from catalog.api import announcing, declared_grants
from catalog.api.announcing import Announcer, AnnouncerDep
from catalog.api.authz import decisions, door_gates, grant_authority, hierarchy, userset_members
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.authz.objects import listed_object
from catalog.api.authz.rungs import DECLARED_GRANTS_SUFFIX, MOST_TABLES_IN_A_BATCH, UUID_KEYED
from catalog.api.declared import DECLARES_WAREHOUSES, admit_change, admit_read
from catalog.api.dependencies import DatabaseDep, FgaClientDep, Resolver, ResolverDep, SettingsDep, TrashedUuidQuery
from catalog.api.pagination import ListLimit
from catalog.api.security import actor_of
from catalog.core.identifiers import parse_identifier, require_names
from catalog.schemas import (
    MOST_SELF_VIEW_QUESTIONS,
    AccessCheckRequest,
    AccessCheckResponse,
    AccessGrantRequest,
    AccessGrantResponse,
    AccessGraphResponse,
    AccessListResponse,
    DeclaredGrant,
    DeclaredGrantList,
    GrantKind,
    GraphEdge,
    GraphNode,
    ManagedAccessRequest,
    ManagedAccessResponse,
    MyPermissionsBatchRequest,
    MyPermissionsBatchResponse,
    MyPermissionsResponse,
    ObjectPermissions,
    RelationGrants,
    ScopedGrant,
    ScopedGrantPage,
    SelfViewItem,
)
from catalog.services import scoped_grants, subject_tuples, trash_doors
from catalog.services.row_holds import GrantedTuple, standing_while_granted
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.settings import FgaSettings


log = logging.getLogger(__name__)

#: Whether the route's gate admitted the caller as the declaring identity, whose change is recorded as git's.
DeclaringDep = Annotated[bool, Depends(grant_authority.admitted_as_declaring)]

table_router = APIRouter(prefix="/management/v1/table", tags=["access"])
namespace_router = APIRouter(prefix="/management/v1/namespace", tags=["access"])
# The router's guard passes the warehouse, project and self-view paths unchecked, so every route on them checks its own
# caller.
warehouse_router = APIRouter(prefix="/management/v1/warehouse", tags=["access"])
project_router = APIRouter(prefix="/management/v1/projects", tags=["access"])
# The path segment is the classification label itself.
classification_router = APIRouter(prefix="/management/v1/classification", tags=["access"])
self_view_router = APIRouter(prefix="/management/v1/access", tags=["access"])
warehouses_router = APIRouter(prefix="/management/v1/warehouses", tags=["access"])


#: The relations the members endpoints grant (`members.py`), which this module refuses.
_MEMBERS_DOOR_RUNGS: Final[frozendict[str, frozenset[str]]] = frozendict({"project": frozenset({"admin", "member"})})


async def _target(resolver: Resolver, fga_type: str, segments: list[str]) -> tuple[str, str | None]:
    """The OpenFGA object the path's id names, and its name: `table:<uuid>` and the table's name, for one.

    A classification label, a warehouse and a project are their own ids, and answer no name.

    Raises:
        TableNotFoundError: No table has the name.
        NamespaceNotFoundError: No namespace has the name.
    """
    canonical = fga_ids.canonical_object_id(segments)
    if fga_type not in ("table", "namespace"):
        return f"{fga_type}:{canonical}", None
    obj = await resolver.object(fga_type, segments)
    if obj is None:
        raise (TableNotFoundError if fga_type == "table" else NamespaceNotFoundError)(f"{fga_type} not found: {canonical}")
    return obj, canonical


@lru_cache
def _grantable_relations(fga_type: str) -> tuple[str, ...]:
    """The relations granted here on `fga_type`: those with a `can_grant_<relation>`, without the members endpoints' own."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            defined = td.get("relations") or {}
            gated = {action.removeprefix("can_grant_") for action in grant_authority.grant_actions(fga_type)}
            return tuple(str(r) for r in defined if r in gated and r not in _MEMBERS_DOOR_RUNGS.get(fga_type, frozenset()))
    return ()


@lru_cache
def _can_relations(fga_type: str) -> tuple[str, ...]:
    """Every `can_*` action the loaded model defines on `fga_type`, sorted.

    OpenFGA refuses a relation its model lacks, and callers read that refusal as an outage (503).
    """
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            return tuple(sorted(r for r in (td.get("relations") or {}) if r.startswith("can_")))
    return ()


async def _access_list(context: AuthzContext, *, resolver: Resolver, fga_type: str, id: str) -> AccessListResponse:
    client = decisions.require_fga(context.settings, context.client, feature="access review")
    segments = parse_identifier(id)
    obj, name = await _target(resolver, fga_type, segments)
    relations = _can_relations(fga_type)
    subject = caller_subject(context.token)
    try:
        # A TaskGroup cancels the siblings of a failed question, so no retry loop outlives the refused request.
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(fga_reads.list_users(client, relation=r, obj=obj)) for r in relations]
    except* ServiceUnavailableError as outage:
        # The gate has audited an allow already, which alone would read as a completed disclosure.
        audit(AuditAction.ACCESS_REVIEW, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise outage.exceptions[0] from None
    audit(AuditAction.ACCESS_REVIEW, AuditOutcome.SUCCESS, subject=subject, resource=obj)
    grants = [
        RelationGrants(relation=relation, users=(listing := task.result()).users, truncated=listing.truncated, also_held_beneath=listing.also_held_beneath)
        for relation, task in zip(relations, tasks, strict=True)
    ]
    if any(g.truncated for g in grants):
        log.warning("access_review_truncated", extra={"object": obj, "relations": [g.relation for g in grants if g.truncated]})
    return AccessListResponse(object=obj, name=name, grants=grants, truncated=any(g.truncated for g in grants))


@table_router.post("/{id}/access/list")
async def list_table_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessListResponse:
    """List who may do what on the table: the subjects holding each `can_*` action.

    Requires `can_review_access`. Counts what is held through a role or through the namespace, warehouse or project above.
    `truncated` is true where an action's list may be missing holders. Refused with 404 (code 4) for no such table or one
    the caller cannot see, or with 403 (code 15) where the caller sees nothing above it, 406 where authorization is off,
    and 503 when the authorization service does not answer.
    """
    return await _access_list(context, resolver=resolver, fga_type="table", id=id)


@namespace_router.post("/{id}/access/list")
async def list_namespace_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessListResponse:
    """List who may do what on the namespace: the subjects holding each `can_*` action.

    Requires `can_review_access`. Counts what is held through a role or through the namespace, warehouse or project above.
    `truncated` is true where an action's list may be missing holders. Whoever holds a grant on something inside the
    namespace sees it too and is not listed, which `also_held_beneath` says on `can_get_metadata`. Refused with 404
    (code 1) for no such namespace or one the caller cannot see, or with 403 (code 15) where the caller sees nothing above
    it, 406 where authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_list(context, resolver=resolver, fga_type="namespace", id=id)


async def require_warehouse_review(id: str, context: AuthzContextDep) -> None:
    """Require `can_read_assignments` on the warehouse."""
    await door_gates.require_relation(context, relation="can_read_assignments", obj=fga_ids.warehouse_object(id))


async def require_warehouse_grant(id: str, *, request: Request, context: AuthzContextDep, resolver: ResolverDep) -> None:
    """Require `can_grant_<relation>` on the warehouse, and refuse a grant that raises the caller's own access."""
    await grant_authority.require_grant_authority(request, context, resolver=resolver, fga_type="warehouse", segments=parse_identifier(id))


async def require_warehouse_revoke(id: str, *, request: Request, context: AuthzContextDep, resolver: ResolverDep) -> None:
    """Require `can_revoke_grant` on the warehouse."""
    await grant_authority.require_revoke_authority(request, context, resolver=resolver, fga_type="warehouse", segments=parse_identifier(id))


async def require_project_review(id: str, context: AuthzContextDep) -> None:
    """Require `can_read_assignments` on the project."""
    await door_gates.require_relation(context, relation="can_read_assignments", obj=fga_ids.project_object(id))


async def require_project_grant(id: str, *, request: Request, context: AuthzContextDep, resolver: ResolverDep) -> None:
    """Require `can_grant_<relation>` on the project, and refuse a grant that raises the caller's own access."""
    await grant_authority.require_grant_authority(request, context, resolver=resolver, fga_type="project", segments=parse_identifier(id))


async def require_project_revoke(id: str, *, request: Request, context: AuthzContextDep, resolver: ResolverDep) -> None:
    """Require `can_revoke_grant` on the project."""
    await grant_authority.require_revoke_authority(request, context, resolver=resolver, fga_type="project", segments=parse_identifier(id))


@warehouse_router.post("/{id}/access/list", dependencies=[Depends(require_warehouse_review)])
async def list_warehouse_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessListResponse:
    """List who may do what on the warehouse: the subjects holding each `can_*` action.

    Requires `can_read_assignments`. Counts what is held through a role or through the project. `truncated` is true where
    an action's list may be missing holders. Whoever holds a grant on something inside the warehouse sees it too and is
    not listed, which `also_held_beneath` says on `can_get_metadata`. Refused with 406 where authorization is off, and
    503 when the authorization service does not answer.
    """
    return await _access_list(context, resolver=resolver, fga_type="warehouse", id=id)


@project_router.post("/{id}/access/list", dependencies=[Depends(require_project_review)])
async def list_project_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessListResponse:
    """List who may do what on the project: the subjects holding each `can_*` action.

    Requires `can_read_assignments`, which the project's security admins hold. Counts what is held through a role.
    `truncated` is true where an action's list may be missing holders. Whoever holds a grant on something inside the
    project sees it too and is not listed, which `also_held_beneath` says on `can_get_metadata`. Refused with 406 where
    authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_list(context, resolver=resolver, fga_type="project", id=id)


class _GrantQuery(BaseModel):
    """What a grant listing narrows to, and where its page resumes."""

    model_config = ConfigDict(frozen=True)

    #: The subject whose grants are listed, as the store holds it; `None` lists every subject's.
    user: str | None
    relation: str | None
    kind: GrantKind | None
    limit: int
    page_token: str | None
    #: The relation, by kind, the caller must hold on an object to be shown its grants; `None` where the route's own
    #: check already covers every object beneath.
    judged_by: frozendict[str, str] | None = None
    #: The same for an object in the trash. A name is free once dropped, so a dropped object under this name may have
    #: lain in another namespace of the same name.
    trashed_judged_by: frozendict[str, str] | None = None


#: The relation asked of each dropped object beneath a namespace's name.
_TRASHED_REVIEWED_BY: Final[frozendict[str, str]] = frozendict({"namespace": "can_review_access", "table": "can_review_access"})


#: What a caller must hold on each object of a project to be shown another subject's grants there. Holding
#: `can_read_assignments` on the project gives it on none of the warehouses, namespaces and tables beneath.
_ASSIGNMENTS_READ_BY: Final[frozendict[str, str]] = frozendict(
    {
        "project": "can_read_assignments",
        "role": "can_read",
        "warehouse": "can_read_assignments",
        "namespace": "can_read_assignments",
        "table": "can_read_assignments",
    }
)
#: What a caller must hold on each object to be shown its own grants there. A registrar, maintainer, tagger or classifier
#: may hold a grant on an object it cannot see, and is not told its name.
_SEEN_BY: Final[frozendict[str, str]] = frozendict(
    {"project": "can_get_metadata", "role": "can_read", "warehouse": "can_get_metadata", "namespace": "can_get_metadata", "table": "can_get_metadata"}
)


async def _grants_in(context: AuthzContext, *, database: Database, resolver: Resolver, scope: scoped_grants.Scope, query: _GrantQuery) -> ScopedGrantPage:
    """A page of the grants in `scope`, audited as an access review.

    One subject's are read from that subject's tuples; everybody's are read object by object, for the page's objects.

    Raises:
        InvalidInputError: The query narrows to a relation nobody can be granted there.
        ServiceUnavailableError: OpenFGA, the catalog's database or the store holding an index did not answer.
    """
    client = decisions.require_fga(context.settings, context.client, feature="grant listing")
    scoped_grants.require_grantable(scope, query.relation, query.kind)
    actor = caller_subject(context.token)
    audited_on = next(iter(scope.own))
    reading = scoped_grants.Reading(database=database, settings=context.settings, roots=resolver.warehouse_root)

    def kept(found: list[ScopedGrant]) -> list[ScopedGrant]:
        return [grant for grant in found if (query.relation is None or grant.relation == query.relation) and (query.kind is None or grant.kind == query.kind)]

    async def of_the_scope(names: dict[str, scoped_grants.Named]) -> dict[str, scoped_grants.Named]:
        trashed = [obj for obj, named in names.items() if named.trashed is not None]
        if not trashed or (shown := _shown_to(context, client, query.trashed_judged_by)) is None:
            return names
        reviewed = await shown(trashed)
        return {obj: named for obj, named in names.items() if named.trashed is None or obj in reviewed}

    try:
        if query.user is not None:
            tuples = await subject_tuples.tuples_naming(client, query.user)
            names = await of_the_scope(await scoped_grants.named_in(reading, scope, {t.object for t in tuples}))
            held = kept(scoped_grants.grants(tuples, names))
            objects = sorted({grant.object for grant in held})
            # Judged before paging: a page token names the last object of its page, so an object the caller may not be
            # shown would leak its id through the token.
            if (shown := _shown_to(context, client, query.judged_by)) is not None:
                allowed = await shown(objects)
                objects = [obj for obj in objects if obj in allowed]

            async def grants_of(batch: Sequence[str]) -> list[ScopedGrant]:
                return [grant for grant in held if grant.object in batch]

        else:
            named = await of_the_scope(await scoped_grants.objects_in(reading, scope, kind=query.kind))
            objects = list(named)

            async def grants_of(batch: Sequence[str]) -> list[ScopedGrant]:
                return kept(scoped_grants.grants(await scoped_grants.tuples_on(client, batch), named))

        page, token = await scoped_grants.page_of(objects, grants_of, after=query.page_token, limit=query.limit)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_REVIEW, AuditOutcome.FAILURE, subject=actor, resource=audited_on, grantee=query.user, reason="unavailable")
        raise
    audit(AuditAction.ACCESS_REVIEW, AuditOutcome.SUCCESS, subject=actor, resource=audited_on, grantee=query.user, delivered=len(page))
    return ScopedGrantPage(grants=page, page_token=token)


def _shown_to(context: AuthzContext, client: OpenFgaClient, judged_by: frozendict[str, str] | None) -> Callable[[Sequence[str]], Awaitable[set[str]]] | None:
    """A function that keeps the objects the caller holds `judged_by`'s relation on, or `None` where nothing is judged."""
    if judged_by is None or context.token is None:
        return None
    caller, rungs = fga_ids.user_object(context.token.subject), judged_by

    async def shown(objects: Sequence[str]) -> set[str]:
        asked = {obj: fga_reads.CheckQuestion(fga_user=caller, relation=rungs[kind], obj=obj) for obj in objects if (kind := obj.partition(":")[0]) in rungs}
        return {obj for obj, allowed in (await fga_reads.check_each(client, asked)).items() if allowed}

    return shown


#: What narrows a grant listing, read off its query.
_GrantUser = Annotated[
    str | None,
    Query(description="List this subject's grants: a principal key (`<idp-id>~<subject>`), `user:<id>`, or a role's assignees (`role:<id>#assignee`)."),
]
_GrantRelation = Annotated[
    str | None, Query(description="List only grants of this relation. Refused with 400 when nobody can be granted it on the objects listed.")
]
_GrantKindQuery = Annotated[GrantKind | None, Query(description="List only grants on objects of this kind.")]
_PageToken = Annotated[str | None, Query(description="The `page_token` of the previous page.")]


@project_router.get("/{id}/grants")
async def list_project_grants(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    limit: ListLimit,
    user: _GrantUser = None,
    relation: _GrantRelation = None,
    kind: _GrantKindQuery = None,
    page_token: _PageToken = None,
) -> ScopedGrantPage:
    """List what one subject was granted on the project, its roles and warehouses, and every namespace and table in them.

    The subject is the caller unless `user` names another. To ask about yourself requires `can_get_metadata` on the project,
    and you are shown your grants on the objects you can see. To ask about anybody else requires `can_read_assignments` on
    the project, and shows their grants only on objects where you hold that permission too: a security admin of the
    project does not hold it on the warehouses, namespaces and tables by that role. Refused with 400 (code 13) for a
    malformed `user` or a `relation` nobody can be granted there, 406 where authorization is off, and 503 when a store does
    not answer.
    """
    decisions.require_fga(context.settings, context.client, feature="grant listing")
    if context.token is None:
        raise UnauthenticatedError("the grant listing needs an authenticated caller")
    caller = fga_ids.user_object(context.token.subject)
    subject = caller if user is None else fga_ids.grantee_object(user)
    judged_by = _SEEN_BY if subject == caller else _ASSIGNMENTS_READ_BY
    await door_gates.require_relation(context, relation=judged_by["project"], obj=fga_ids.project_object(id))
    scope = await scoped_grants.for_project(database, id)
    return await _grants_in(
        context,
        database=database,
        resolver=resolver,
        scope=scope,
        query=_GrantQuery(
            user=subject,
            relation=relation,
            kind=kind,
            limit=limit,
            page_token=page_token,
            judged_by=judged_by,
        ),
    )


@warehouses_router.get("/{warehouse_id}/grants")
async def list_warehouse_grants(
    *,
    warehouse_id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    limit: ListLimit,
    user: _GrantUser = None,
    relation: _GrantRelation = None,
    kind: _GrantKindQuery = None,
    page_token: _PageToken = None,
) -> ScopedGrantPage:
    """List every grant made on the warehouse and on each namespace and table in it.

    Requires `can_read_assignments` on the warehouse. Refused with 400 (code 13) for a malformed `user` or a `relation`
    nobody can be granted there, 406 where authorization is off, and 503 when a store does not answer.
    """
    await require_warehouse_review(warehouse_id, context)
    subject = None if user is None else fga_ids.grantee_object(user)
    return await _grants_in(
        context,
        database=database,
        resolver=resolver,
        scope=scoped_grants.for_warehouse(warehouse_id),
        query=_GrantQuery(user=subject, relation=relation, kind=kind, limit=limit, page_token=page_token),
    )


@namespace_router.get("/{id}/grants")
async def list_namespace_grants(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    limit: ListLimit,
    user: _GrantUser = None,
    relation: _GrantRelation = None,
    kind: _GrantKindQuery = None,
    page_token: _PageToken = None,
) -> ScopedGrantPage:
    """List every grant made on the namespace and on each namespace and table beneath it.

    Requires `can_review_access` on the namespace. A dropped object that can still be restored is listed only where you
    hold that permission on it too. Refused with 404 (code 1) for no such namespace or one the caller cannot see, or with
    403 (code 15) where the caller sees nothing above it, 400 (code 13) for a malformed `user` or a `relation` nobody can
    be granted there, 406 where authorization is off, and 503 when a store does not answer.
    """
    obj, name = await _target(resolver, "namespace", parse_identifier(id))
    subject = None if user is None else fga_ids.grantee_object(user)
    return await _grants_in(
        context,
        database=database,
        resolver=resolver,
        scope=scoped_grants.for_namespace(obj, name or id),
        query=_GrantQuery(user=subject, relation=relation, kind=kind, limit=limit, page_token=page_token, trashed_judged_by=_TRASHED_REVIEWED_BY),
    )


def _grantee_key(user: str) -> str:
    """A stored tuple's user as a grant request spells it: a principal's key, or a userset as written."""
    kind, _, rest = user.partition(":")
    return fga_ids.subject_of(rest) if kind == "user" and "#" not in rest else user


async def _declared_grants(context: AuthzContext, *, database: Database, obj: str) -> DeclaredGrantList:
    """Each relation the declaring identity recorded on `obj`, and whether the store holds its tuple without a time limit.

    Raises:
        UnsupportedOperationError: Authorization is off.
        ServiceUnavailableError: OpenFGA did not answer, or the catalog's database did not.
    """
    client = decisions.require_fga(context.settings, context.client, feature="declared grants")
    recorded = await declared_grants.granted_on(database, obj)
    since = {(t.user, t.relation): t.since for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj and t.condition is None}
    return DeclaredGrantList(
        grants=[
            DeclaredGrant(
                grantee=_grantee_key(user),
                relation=relation,
                held=(user, relation) in since,
                written=recorded[user, relation],
                since=since.get((user, relation)),
            )
            for user, relation in sorted(recorded)
        ]
    )


async def _require_declared_read(request: Request, context: AuthzContext, *, fga_type: str, id: str) -> None:
    """Admit the declaring identity, or a caller holding `can_read_assignments` on the project or warehouse."""
    if await grant_authority.admit_the_declaring_identity(request, context, fga_type=fga_type, segments=parse_identifier(id)):
        return
    await door_gates.require_relation(context, relation="can_read_assignments", obj=fga_ids.addressed_object(fga_type, parse_identifier(id)))


async def require_project_declared_read(id: str, *, request: Request, context: AuthzContextDep) -> None:
    """Check the caller of a project's declared grants."""
    await _require_declared_read(request, context, fga_type="project", id=id)


async def require_warehouse_declared_read(id: str, *, request: Request, context: AuthzContextDep) -> None:
    """Check the caller of a warehouse's declared grants."""
    await _require_declared_read(request, context, fga_type="warehouse", id=id)


@project_router.get(f"/{{id}}/{DECLARED_GRANTS_SUFFIX}", dependencies=[Depends(require_project_declared_read)])
async def list_project_declared_grants(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> DeclaredGrantList:
    """List the grants on the project that git declares.

    Requires `can_read_assignments` on the project, or `can_declare_grants` on the estate, which the identity that applies
    git's declaration holds. `held` says whether the grant stands without a time limit, and `written` whether that
    identity made it: false where the subject already held it. Refused with 406 where authorization is off, and 503 when a
    store does not answer.
    """
    return await _declared_grants(context, database=database, obj=fga_ids.project_object(id))


@warehouse_router.get(f"/{{id}}/{DECLARED_GRANTS_SUFFIX}", dependencies=[Depends(require_warehouse_declared_read)])
async def list_warehouse_declared_grants(*, id: str, context: AuthzContextDep, database: DatabaseDep) -> DeclaredGrantList:
    """List the grants on the warehouse that git declares.

    Requires `can_read_assignments` on the warehouse, or `can_declare_grants` on the estate, which the identity that
    applies git's declaration holds. `held` says whether the grant stands without a time limit, and `written` whether that
    identity made it: false where the subject already held it. Refused with 406 where authorization is off, and 503 when a
    store does not answer.
    """
    return await _declared_grants(context, database=database, obj=fga_ids.warehouse_object(id))


@namespace_router.get(f"/{{id}}/{DECLARED_GRANTS_SUFFIX}")
async def list_namespace_declared_grants(*, id: str, context: AuthzContextDep, resolver: ResolverDep, database: DatabaseDep) -> DeclaredGrantList:
    """List the grants on the namespace that git declares.

    Requires `can_read_assignments` on the namespace, or `can_declare_grants` on the estate, which the identity that
    applies git's declaration holds. `held` says whether the grant stands without a time limit, and `written` whether that
    identity made it: false where the subject already held it. Refused with 404 (code 1) for no such namespace or one the
    caller cannot see, or with 403 (code 15) where the caller sees nothing above it and is not that identity, 406 where
    authorization is off, and 503 when a store does not answer.
    """
    obj, _ = await _target(resolver, "namespace", parse_identifier(id))
    return await _declared_grants(context, database=database, obj=obj)


async def _access_check(
    context: AuthzContext,
    *,
    resolver: Resolver,
    fga_type: str,
    id: str,
    body: AccessCheckRequest,
) -> AccessCheckResponse:
    """Whether the body's user holds its relation on the object, audited.

    A relation the model lacks is refused here (400), since OpenFGA's own refusal of it would read as an outage.
    """
    client = decisions.require_fga(context.settings, context.client, feature="access simulation")
    if body.relation not in _can_relations(fga_type):
        raise InvalidInputError(f"{body.relation!r} is not a can_* relation on {fga_type}")
    segments = parse_identifier(id)
    obj, name = await _target(resolver, fga_type, segments)
    subject = caller_subject(context.token)
    # `grantee_object` qualifies the user, so ask with `check_fga_user`: `fga_reads.check` would qualify it a second time,
    # to `user:user:…`, and deny everybody.
    user = fga_ids.grantee_object(body.user)
    asked, membership = userset_members.as_a_member(user)
    try:
        allowed = await fga_reads.check_fga_user(client, fga_user=asked, relation=body.relation, obj=obj, contextual_tuples=membership)
    except ServiceUnavailableError:
        audit(
            AuditAction.ACCESS_SIMULATE, AuditOutcome.FAILURE, subject=subject, resource=obj, grantee=user, relation=body.relation, reason="authz_unavailable"
        )
        raise
    audit(AuditAction.ACCESS_SIMULATE, AuditOutcome.SUCCESS, subject=subject, resource=obj, grantee=user, relation=body.relation, allowed=allowed)
    return AccessCheckResponse(object=obj, name=name, user=user, relation=body.relation, allowed=allowed)


@table_router.post("/{id}/access/check")
async def check_table_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep, body: AccessCheckRequest) -> AccessCheckResponse:
    """Tell whether `user` holds `relation` on the table.

    Requires `can_review_access`. `relation` is a `can_*` action of a table, and any other is refused with 400 (code 13).
    A role's assignees (`role:<id>#assignee`) are answered for one assignee who holds nothing else. Refused with 404
    (code 4) for no such table or one the caller cannot see, or with 403 (code 15) where the caller sees nothing above
    it, 406 where authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_check(context, resolver=resolver, fga_type="table", id=id, body=body)


@namespace_router.post("/{id}/access/check")
async def check_namespace_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep, body: AccessCheckRequest) -> AccessCheckResponse:
    """Tell whether `user` holds `relation` on the namespace.

    Requires `can_review_access`. `relation` is a `can_*` action of a namespace, and any other is refused with 400
    (code 13). A role's assignees (`role:<id>#assignee`) are answered for one assignee who holds nothing else. Refused
    with 404 (code 1) for no such namespace or one the caller cannot see, or with 403 (code 15) where the caller sees
    nothing above it, 406 where authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_check(context, resolver=resolver, fga_type="namespace", id=id, body=body)


async def _my_permissions(context: AuthzContext, *, resolver: Resolver, fga_type: str, id: str) -> MyPermissionsResponse:
    """The caller's own verdict on every `can_*` action of the object.

    The subject is the bearer's alone: a `user` parameter here would tell any reader what somebody else may do. Not
    audited, because it says nothing about anybody else.
    """
    client = decisions.require_fga(context.settings, context.client, feature="permission self-view")
    if context.token is None:
        raise UnauthenticatedError("the permission self-view needs an authenticated caller")
    segments = parse_identifier(id)
    obj, name = await _target(resolver, fga_type, segments)
    subject = fga_ids.user_object(context.token.subject)
    relations = _can_relations(fga_type)
    # The route's gate has checked that the caller may see the object.
    (permissions,) = await _permissions_of(client, subject, [_SelfQuestion(obj=obj, relations=relations)])
    return MyPermissionsResponse(object=obj, name=name, subject=subject, permissions=permissions)


class _SelfQuestion(BaseModel):
    """What the caller asks about one object: its `relations`, answered only where it holds `visible_by` there."""

    model_config = ConfigDict(frozen=True)

    #: `None` for a name that resolves to no object, which answers every relation false.
    obj: str | None
    relations: tuple[str, ...]
    #: The relation that shows the object to its holder; `None` where the route's gate has checked it.
    visible_by: str | None = None


async def _permissions_of(client: OpenFgaClient, subject: str, asked: Sequence[_SelfQuestion]) -> list[dict[str, bool]]:
    """`subject`'s verdict on each question's relations, in the order asked.

    An object that does not exist, one with an id OpenFGA does not accept and one the subject may not see all answer every
    relation false, so the answer does not tell them apart.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer an item.
    """
    questions: dict[str, fga_reads.CheckQuestion] = {}
    for question in asked:
        if question.obj is None or not fga_ids.is_object_id(question.obj):
            continue
        for relation in (*question.relations, *(() if question.visible_by is None else (question.visible_by,))):
            # A caller may grant only what it holds without a time limit (`authorize_grant`).
            held = fga_reads.PAST_EVERY_BOX if relation.startswith("can_grant_") else None
            questions.setdefault(_pair(relation, question.obj), fga_reads.CheckQuestion(fga_user=subject, relation=relation, obj=question.obj, context=held))
    answered = await fga_reads.check_each(client, questions)

    def verdicts(question: _SelfQuestion) -> dict[str, bool]:
        obj = question.obj
        if obj is None or not fga_ids.is_object_id(obj):
            return dict.fromkeys(question.relations, False)
        if question.visible_by is not None and not answered[_pair(question.visible_by, obj)]:
            return dict.fromkeys(question.relations, False)
        return {relation: answered[_pair(relation, obj)] for relation in question.relations}

    return [verdicts(question) for question in asked]


def _pair(relation: str, obj: str) -> str:
    """The key of one question. An object id holds no space, so two questions never share one."""
    return f"{relation} {obj}"


@table_router.post("/{id}/access/my-permissions")
async def list_my_table_permissions(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> MyPermissionsResponse:
    """Tell the caller which `can_*` actions it holds on the table.

    Requires `can_get_metadata`. Refused with 404 (code 4) for no such table, 406 where authorization is off, and 503 when
    the authorization service does not answer.
    """
    return await _my_permissions(context, resolver=resolver, fga_type="table", id=id)


@namespace_router.post("/{id}/access/my-permissions")
async def list_my_namespace_permissions(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> MyPermissionsResponse:
    """Tell the caller which `can_*` actions it holds on the namespace.

    Requires `can_get_metadata`. Refused with 404 (code 1) for no such namespace, 406 where authorization is off, and 503
    when the authorization service does not answer.
    """
    return await _my_permissions(context, resolver=resolver, fga_type="namespace", id=id)


@warehouse_router.post("/{id}/access/my-permissions")
async def list_my_warehouse_permissions(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> MyPermissionsResponse:
    """Tell the caller which `can_*` actions it holds on the warehouse.

    Requires `can_get_metadata`. Refused with 406 where authorization is off, and 503 when the authorization service does
    not answer.
    """
    await door_gates.require_relation(context, relation="can_get_metadata", obj=fga_ids.warehouse_object(id))
    return await _my_permissions(context, resolver=resolver, fga_type="warehouse", id=id)


@project_router.post("/{id}/access/my-permissions")
async def list_my_project_permissions(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> MyPermissionsResponse:
    """Tell the caller which `can_*` actions it holds on the project.

    Requires `can_get_metadata`, which whoever may see something in the project holds. Anybody else is refused with 403
    (code 15), whether or not the project exists. Refused with 406 where authorization is off, and 503 when the
    authorization service does not answer.
    """
    await door_gates.require_relation(context, relation="can_get_metadata", obj=fga_ids.project_object(id))
    return await _my_permissions(context, resolver=resolver, fga_type="project", id=id)


class _AccessChange(BaseModel):
    """A grant or a revoke, and how it is audited, announced and answered."""

    model_config = ConfigDict(frozen=True)

    granted: bool
    event: AuditAction
    action: Literal["grant_added", "grant_revoked"]
    door: str


_GRANT = _AccessChange(granted=True, event=AuditAction.ACCESS_GRANT, action="grant_added", door="access_grant")
_REVOKE = _AccessChange(granted=False, event=AuditAction.ACCESS_REVOKE, action="grant_revoked", door="access_revoke")


class _AccessTarget(BaseModel):
    """The object a grant or revoke is on, and the subject and relation its body names."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    fga_type: str
    id: str
    body: AccessGrantRequest
    #: The database that records what the declaring identity granted; `None` on a kind git declares no grant on.
    ledger: SkipValidation[Database] | None = None
    #: Whether the caller was admitted as the declaring identity, whose change is recorded as git's.
    declaring: bool = False


#: The hold on its object's row that a grant writes its tuple inside.
type _Hold = Callable[[GrantedTuple], AbstractAsyncContextManager[None]]


async def _grant_access(
    context: AuthzContext, *, announcer: Announcer, resolver: Resolver, target: _AccessTarget, hold: _Hold | None = None
) -> AccessGrantResponse:
    """Grant one relation, writing its tuple inside `hold` where the object has a row to hold.

    Raises:
        InvalidInputError: The subject is a principal under an idp id no configured issuer names.
    """
    fga_ids.require_a_named_issuer(fga_ids.grantee_object(target.body.user), context.settings.named_idp_ids)
    return await _change_access(
        context,
        announcer=announcer,
        resolver=resolver,
        target=target,
        change=_GRANT,
        store=fga_writes.write_tuples,  # noqa: TID251
        hold=hold,
    )


async def _revoke_access(context: AuthzContext, *, announcer: Announcer, resolver: Resolver, target: _AccessTarget) -> AccessGrantResponse:
    """Revoke one relation."""
    return await _change_access(
        context,
        announcer=announcer,
        resolver=resolver,
        target=target,
        change=_REVOKE,
        store=fga_writes.delete_tuples,  # noqa: TID251
        hold=None,
    )


async def _standing(resolver: Resolver, fga_type: str, segments: list[str]) -> tuple[str, str | None]:
    """The object that stands under the name, refused where `?uuid=` names another.

    Raises:
        TableNotFoundError: No standing table has the name and uuid.
        NamespaceNotFoundError: No standing namespace has.
    """
    obj, name = await _target(resolver, fga_type, segments)
    if resolver.wanted_uuid is not None and fga_type in UUID_KEYED and obj != f"{fga_type}:{resolver.wanted_uuid}":
        absent = TableNotFoundError if fga_type == "table" else NamespaceNotFoundError
        raise absent(f"no {fga_type} {name} has the uuid {resolver.wanted_uuid!r}")
    return obj, name


async def _revoked_on(resolver: Resolver, fga_type: str, segments: list[str]) -> tuple[str, str | None]:
    """The object a revoke acts on, and its name: the one that stands, or else a dropped one.

    An undrop would bring a dropped object's grants back.

    Raises:
        TableNotFoundError: No table has the name and uuid, standing or dropped.
        NamespaceNotFoundError: No namespace has.
        InvalidTableStateError: Several dropped objects held the name, and the request names none by `?uuid=`.
    """
    if not await resolver.dropped_to_revoke_on(fga_type, segments):
        return await _standing(resolver, fga_type, segments)
    admitted = await resolver.admitted_trash("table" if fga_type == "table" else "namespace", segments)
    canonical = fga_ids.canonical_object_id(segments)
    record = trash_doors.the_one_named(admitted, kind=fga_type, name=canonical, act="revoke on")
    return fga_ids.object_of(record.kind, record.uuid), canonical


async def _declared_on(resolver: Resolver, target: _AccessTarget, ledger: Database, *, segments: list[str], grantee: str) -> list[tuple[str, str | None]]:
    """The objects the declaring identity's revoke acts on, each with its name.

    They are the one the name resolves to, and each namespace dropped under it that `ledger` records the relation on: an
    undrop would otherwise bring back a grant that git has stopped declaring, and a declaration names no uuid.

    Raises:
        NamespaceNotFoundError: No namespace has the name and uuid, standing or dropped with the relation recorded.
    """
    dropped: list[tuple[str, str | None]] = []
    for record in await resolver.admitted_trash("namespace", segments) if target.fga_type == "namespace" else ():
        rung = fga_writes.ClientTuple(user=grantee, relation=target.body.relation, object=fga_ids.namespace_object(record.uuid))
        if await declared_grants.is_recorded(ledger, rung):
            dropped.append((rung.object, record.id))
    if dropped and (resolver.wanted_uuid is not None or await resolver.object("namespace", segments) is None):
        return dropped
    return [await _standing(resolver, target.fga_type, segments), *dropped]


async def _change_access(
    context: AuthzContext,
    *,
    announcer: Announcer,
    resolver: Resolver,
    target: _AccessTarget,
    change: _AccessChange,
    store: fga_writes.TupleStore,
    hold: _Hold | None,
) -> AccessGrantResponse:
    """Grant or revoke one relation for one subject. The caller was authorized by the route's gate.

    Repeating a grant or a revoke changes nothing. The declaring identity's change is git's (ADR 0235 §8): each relation
    it grants is recorded, also one the subject already held, and its revoke removes only a tuple it wrote. That revoke
    may act on several objects and answers for the first, `changed` where any was. One that failed part-way is finished
    by asking again.

    Raises:
        InvalidInputError: The relation is not one granted here, the model does not let it name this subject, or the
            subject is a role of another project.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    fga_type, body = target.fga_type, target.body
    client = decisions.require_fga(context.settings, context.client, feature="access mutation")
    grantable = _grantable_relations(fga_type)
    if body.relation not in grantable:
        raise InvalidInputError(f"{body.relation!r} is not a grantable rung on {fga_type} (one of {', '.join(grantable)})")
    segments = parse_identifier(target.id)
    actor = caller_subject(context.token)
    grantee = fga_ids.grantee_object(body.user)
    if change.granted:
        objects = [await _target(resolver, fga_type, segments)]
    elif target.declaring and target.ledger is not None:
        objects = await _declared_on(resolver, target, target.ledger, segments=segments, grantee=grantee)
    else:
        objects = [await _revoked_on(resolver, fga_type, segments)]
    grant_authority.refuse_a_subject_the_model_does_not_name(grantee, fga_type=fga_type, relation=body.relation)
    if change.granted:
        await grant_authority.refuse_a_cross_tenant_role_grant(client, grantee, fga_type=fga_type, segments=segments, resolver=resolver)
    ledger = _Ledger(database=target.ledger, declaring=target.declaring) if target.ledger is not None else None
    answers: list[AccessGrantResponse] = []
    for obj, name in objects:
        granted = GrantedTuple(client=client, tuple=fga_writes.ClientTuple(user=grantee, relation=body.relation, object=obj), actor=actor)
        answers.append(await _change_on(context, granted, name=name, announcer=announcer, change=change, store=store, ledger=ledger, hold=hold))
    return answers[0].model_copy(update={"changed": any(answer.changed for answer in answers)})


async def _change_on(
    context: AuthzContext,
    granted: GrantedTuple,
    *,
    name: str | None,
    announcer: Announcer,
    change: _AccessChange,
    store: fga_writes.TupleStore,
    ledger: _Ledger | None,
    hold: _Hold | None,
) -> AccessGrantResponse:
    """Grant or revoke one tuple, announced and audited, or leave it where it stands as asked.

    The announcement is filed before the write, so a request that stops after the write is still announced.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    tup = granted.tuple
    answer = AccessGrantResponse(
        object=tup.object, name=name, user=tup.user, relation=tup.relation, granted=change.granted, changed=await _changes(granted, change, ledger)
    )
    if not answer.changed:
        await _left_as_it_stands(granted, change, ledger)
        return answer
    told = announcing.grant_announcement(tup, action=change.action, actor=actor_of(context.token), object_name=name)
    async with announcer.announcing(door=change.door, target=tup.object, announcements=[told]) as filing:
        try:
            await _stored(granted, change, store=store, ledger=ledger, hold=hold)
        except ServiceUnavailableError:
            audit(change.event, AuditOutcome.FAILURE, subject=granted.actor, resource=tup.object, grantee=tup.user, relation=tup.relation)
            raise
        # `fga_writes` audits the tuple too, but not as `access_grant` or `access_revoke`.
        audit(change.event, AuditOutcome.SUCCESS, subject=granted.actor, resource=tup.object, grantee=tup.user, relation=tup.relation)
        await filing.send(told)
    return answer


async def _left_as_it_stands(granted: GrantedTuple, change: _AccessChange, ledger: _Ledger | None) -> None:
    """Finish a change that writes no tuple. It is audited as changing nothing and not announced.

    The declaring identity's grant of a relation the subject already held is recorded as declared by git and not written
    by the identity, and its revoke of one drops that record and leaves the tuple. Anybody else's revoke of a recorded
    relation that is gone drops the record.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    tup = granted.tuple
    if ledger is not None and ledger.declaring and change.granted:
        await declared_grants.claimed(ledger.database, granted)
    elif ledger is not None and ledger.declaring:
        await declared_grants.let_go(ledger.database, tup)
    elif ledger is not None and not change.granted:
        await declared_grants.taken_away(ledger.database, granted)
    audit(change.event, AuditOutcome.SUCCESS, subject=granted.actor, resource=tup.object, grantee=tup.user, relation=tup.relation, changed="nothing")


async def _changes(granted: GrantedTuple, change: _AccessChange, ledger: _Ledger | None) -> bool:
    """Whether the grant or revoke changes the store.

    A grant does where the tuple is missing or has a time limit, and a revoke where it is there at all. The declaring
    identity's revoke does only where it wrote the tuple.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if change.granted:
        return not await granted.held()
    if ledger is not None and ledger.declaring:
        return await declared_grants.wrote(ledger.database, granted.tuple) is True
    return await granted.standing()


class _Ledger(BaseModel):
    """Where the declaring identity's grants on the object are recorded, and whether this caller is that identity."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    declaring: bool


async def _stored(granted: GrantedTuple, change: _AccessChange, *, store: fga_writes.TupleStore, ledger: _Ledger | None, hold: _Hold | None) -> None:
    """Write or delete the tuple inside its object's hold, and keep the declaring identity's record of it.

    The record is written before a tuple that identity grants and removed after one it revokes. Anybody else's revoke of
    a recorded relation drops the record too.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    tup = granted.tuple
    recording = ledger is not None and ledger.declaring and change.granted
    async with (
        declared_grants.recorded_first(ledger.database, granted) if ledger is not None and recording else nullcontext(),
        nullcontext() if hold is None else hold(granted),
    ):
        await store(granted.client, [tup], actor=granted.actor, origin="grant_api")
    if ledger is None or change.granted:
        return
    if ledger.declaring:
        await declared_grants.revoked(ledger.database, granted)
    else:
        await declared_grants.taken_away(ledger.database, granted)


@table_router.post("/{id}/access/grant")
async def grant_table_access(
    *, id: str, context: AuthzContextDep, announcer: AnnouncerDep, resolver: ResolverDep, body: AccessGrantRequest
) -> AccessGrantResponse:
    """Grant one relation on the table to a user or to a role's assignees.

    Requires `can_grant_<relation>`: a holder of `manage_grants` may grant any relation, and a holder of `pass_grants`
    only one it holds itself without a time limit, and never `owner`, `manage_grants` or `pass_grants`. Refused with 403
    (code 15) for a relation that cannot be granted on a table and for a grant that would raise the caller's own access,
    400 (code 13) for a subject of an unknown issuer or a role of another project, 404 (code 4) for no such table or one
    the caller cannot see, or 403 (code 15) where the caller sees nothing above it, 406 where authorization is off, and
    503 when the authorization service does not answer. A repeat answers `changed: false`. Announced as `grant_added`.
    """
    return await _grant_access(context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="table", id=id, body=body))


@table_router.post("/{id}/access/revoke")
async def revoke_table_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    body: AccessGrantRequest,
    uuid: TrashedUuidQuery = None,  # noqa: ARG001
) -> AccessGrantResponse:
    """Revoke one relation on the table from a user or from a role's assignees.

    Requires `can_revoke_grant`, whatever the relation: a holder of `pass_grants` may grant and not revoke. Where no table
    has the name, the revoke acts on the dropped table that had it, because restoring the table would bring the grant
    back. Where several had it, name one with `uuid`, or the request is refused with 409 (code 19) and lists them. Refused
    with 404 (code 4) for no such table or one the caller cannot see, or with 403 (code 15) where the caller sees nothing
    above it, 406 where authorization is off, and 503 when the authorization service does not answer. A revoke of a
    relation the subject does not hold answers `changed: false`. Announced as `grant_revoked`.
    """
    return await _revoke_access(context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="table", id=id, body=body))


@namespace_router.post("/{id}/access/grant")
async def grant_namespace_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
) -> AccessGrantResponse:
    """Grant one relation on the namespace to a user or to a role's assignees.

    Requires `can_grant_<relation>`: a holder of `manage_grants` may grant any relation, and a holder of `pass_grants`
    only one it holds itself without a time limit, and never `owner`, `manage_grants` or `pass_grants`.

    The identity that applies git's declaration needs `can_declare_grants` on the estate instead, and its grant is
    recorded as git's. Refused with 403 (code 15) for a relation that cannot be granted on a namespace and for a grant
    that would raise the caller's own access, 400 (code 13) for a subject of an unknown issuer or a role of another
    project, 404 (code 1) for no such namespace or one the caller cannot see, or 403 (code 15) where the caller sees
    nothing above it and does not apply git's declaration, 406 where authorization is off, and 503 when the authorization
    service does not answer. A repeat answers `changed: false`. Announced as `grant_added`.
    """
    return await _grant_access(
        context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="namespace", id=id, body=body, ledger=database, declaring=declaring)
    )


@warehouse_router.post("/{id}/access/grant", dependencies=[Depends(require_warehouse_grant)])
async def grant_warehouse_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
) -> AccessGrantResponse:
    """Grant one relation on the warehouse to a user or to a role's assignees.

    Requires `can_grant_<relation>`: a holder of `manage_grants` may grant any relation, and a holder of `pass_grants`
    only one it holds itself without a time limit, and never `owner`, `decider`, `manage_grants` or `pass_grants`.

    The identity that applies git's declaration needs `can_declare_grants` on the estate instead, and its grant is
    recorded as git's. Refused with 403 (code 15) for a relation that cannot be granted on a warehouse and for a grant
    that would raise the caller's own access, 400 (code 13) for a subject of an unknown issuer or a role of another
    project, 403 (code 15) for no such warehouse, as without the permission (404 for the identity that applies git's
    declaration), 409 (code 14) once its deletion has started, 406 where authorization is off, and 503 when the
    authorization service does not answer. A repeat answers `changed: false`. Announced as `grant_added`.
    """

    def hold(granted: GrantedTuple) -> AbstractAsyncContextManager[None]:
        return standing_while_granted(database, kind="warehouse", object_id=id, granted=granted)

    return await _grant_access(
        context,
        announcer=announcer,
        resolver=resolver,
        target=_AccessTarget(fga_type="warehouse", id=id, body=body, ledger=database, declaring=declaring),
        hold=hold,
    )


@warehouse_router.post("/{id}/access/revoke", dependencies=[Depends(require_warehouse_revoke)])
async def revoke_warehouse_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
) -> AccessGrantResponse:
    """Revoke one relation on the warehouse from a user or from a role's assignees.

    Requires `can_revoke_grant`, whatever the relation: a holder of `pass_grants` may grant and not revoke. The identity
    that applies git's declaration needs `can_declare_grants` on the estate instead, and removes only a grant it made.
    Refused with 406 where authorization is off, and 503 when the authorization service does not answer. A revoke of a
    relation the subject does not hold answers `changed: false`. Announced as `grant_revoked`.
    """
    return await _revoke_access(
        context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="warehouse", id=id, body=body, ledger=database, declaring=declaring)
    )


@project_router.post("/{id}/access/grant", dependencies=[Depends(require_project_grant)])
async def grant_project_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
) -> AccessGrantResponse:
    """Grant one relation on the project to a user or to a role's assignees.

    The relations are `decider`, which lets a user ask what others may do on the project's objects and names a user only;
    `security_admin` and `role_creator`, over the project's grants and roles without its data; and `modifier` and
    `describer`, which reach every warehouse of the project. `admin` and `member` are granted at the project's members and
    refused here with 400 (code 13).

    Requires `can_grant_<relation>`. The identity that applies git's declaration needs `can_declare_grants` on the estate
    instead, and its grant is recorded as git's. Refused with 403 (code 15) for any other relation and for a grant that
    would raise the caller's own access, 400 (code 13) for a subject of an unknown issuer or a role of another project, 403
    (code 15) for no such project, as without the permission (404 for the identity that applies git's declaration), 409
    (code 14) once its deletion has started, 406 where authorization is off, and 503 when the authorization service does
    not answer. A repeat answers `changed: false`. Announced as `grant_added`.
    """

    def hold(granted: GrantedTuple) -> AbstractAsyncContextManager[None]:
        return standing_while_granted(database, kind="project", object_id=id, granted=granted)

    return await _grant_access(
        context,
        announcer=announcer,
        resolver=resolver,
        target=_AccessTarget(fga_type="project", id=id, body=body, ledger=database, declaring=declaring),
        hold=hold,
    )


@project_router.post("/{id}/access/revoke", dependencies=[Depends(require_project_revoke)])
async def revoke_project_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
) -> AccessGrantResponse:
    """Revoke one relation on the project from a user or from a role's assignees.

    Requires `can_revoke_grant`, which the project's security admins hold. The identity that applies git's declaration
    needs `can_declare_grants` on the estate instead, and removes only a grant it made. `admin` and `member` are revoked at
    the project's members and refused here with 400 (code 13). Refused with 406 where authorization is off, and 503 when
    the authorization service does not answer. A revoke of a relation the subject does not hold answers `changed: false`.
    Announced as `grant_revoked`.
    """
    return await _revoke_access(
        context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="project", id=id, body=body, ledger=database, declaring=declaring)
    )


@namespace_router.post("/{id}/access/revoke")
async def revoke_namespace_access(
    *,
    id: str,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    declaring: DeclaringDep,
    body: AccessGrantRequest,
    uuid: TrashedUuidQuery = None,  # noqa: ARG001
) -> AccessGrantResponse:
    """Revoke one relation on the namespace from a user or from a role's assignees.

    Requires `can_revoke_grant`, whatever the relation: a holder of `pass_grants` may grant and not revoke. Where no
    namespace has the name, the revoke acts on the dropped namespace that had it, because restoring it would bring the
    grant back. Where several had it, name one with `uuid`, or the request is refused with 409 (code 19) and lists them.

    The identity that applies git's declaration needs `can_declare_grants` on the estate instead. It removes only a grant
    it made, on the namespace that has the name and on every dropped one that had it.

    Refused with 404 (code 1) for no such namespace or one the caller cannot see, or with 403 (code 15) where the caller
    sees nothing above it and does not apply git's declaration, 406 where authorization is off, and 503 when the
    authorization service does not answer. A revoke of a relation the subject does not hold answers `changed: false`.
    Announced as `grant_revoked`.
    """
    return await _revoke_access(
        context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="namespace", id=id, body=body, ledger=database, declaring=declaring)
    )


@classification_router.post("/{id}/access/grant")
async def grant_classification_access(
    *, id: str, context: AuthzContextDep, announcer: AnnouncerDep, resolver: ResolverDep, body: AccessGrantRequest
) -> AccessGrantResponse:
    """Let a user or a role's assignees apply this classification label (`apply`), or grant it on (`pass_grants`).

    Each label is granted on its own, so somebody trusted with `pii` need not be trusted with `restricted`. Requires
    `can_grant_<relation>`: the label's curators and the estate's admins may grant both, and a holder of `pass_grants` only
    `apply`, where it holds that itself without a time limit. Refused with 403 (code 15) for any other relation and for a
    grant that would raise the caller's own access, 400 (code 13) for a subject of an unknown issuer, 406 where
    authorization is off, and 503 when the authorization service does not answer. A repeat answers `changed: false`.
    Announced as `grant_added`.
    """
    return await _grant_access(context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="classification", id=id, body=body))


@classification_router.post("/{id}/access/revoke")
async def revoke_classification_access(
    *, id: str, context: AuthzContextDep, announcer: AnnouncerDep, resolver: ResolverDep, body: AccessGrantRequest
) -> AccessGrantResponse:
    """Revoke `apply` or `pass_grants` on this classification label from a user or from a role's assignees.

    Requires `can_revoke_grant`, which the label's curators and the estate's admins hold. Refused with 406 where
    authorization is off, and 503 when the authorization service does not answer. A revoke of a relation the subject does
    not hold answers `changed: false`. Announced as `grant_revoked`.
    """
    return await _revoke_access(context, announcer=announcer, resolver=resolver, target=_AccessTarget(fga_type="classification", id=id, body=body))


@classification_router.post("/{id}/access/my-permissions")
async def list_my_classification_permissions(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> MyPermissionsResponse:
    """Tell the caller which `can_*` actions it holds on the classification label.

    Requires `can_get_metadata`, which whoever may apply the label holds. Refused with 406 where authorization is off, and
    503 when the authorization service does not answer.
    """
    return await _my_permissions(context, resolver=resolver, fga_type="classification", id=id)


#: The relation that shows an object to its holder. Holding an action does not imply it: a table's maintainer holds
#: `can_maintain` and not `can_get_metadata`.
_VISIBLE_BY: Final = "can_get_metadata"


def _asked_segments(item: SelfViewItem) -> list[str]:
    """The segments of the name or id `item` asks about.

    Raises:
        InvalidInputError: A table's or namespace's name has a segment that is not a name.
    """
    segments = parse_identifier(item.id)
    if item.kind in ("table", "namespace"):
        require_names(segments)
    return segments


async def _asked_object(resolver: Resolver, item: SelfViewItem, segments: list[str]) -> str | None:
    """The object `item` names, or `None` where no object of the kind has the name or it records no uuid.

    With a uuid that is the object dropped under the name, or standing there, which has that uuid. The uuid is the
    caller's own text, so OpenFGA is asked only about one the catalog holds under the name.

    A namespace name of one segment is a warehouse, and answers `None` here.
    """
    match item.kind:
        case "table" | "namespace" as kind:
            if not segments:
                return None
            wanted = None if item.uuid is None else fga_ids.object_of(kind, item.uuid)
            if wanted is not None and any(record.uuid == item.uuid for record in await resolver.trashed(kind, segments)):
                return wanted
            obj = await listed_object(resolver, kind, item.id, segments=segments)
            return obj if obj is not None and obj.startswith(f"{kind}:") and wanted in (None, obj) else None
        case _:
            return f"{item.kind}:{fga_ids.canonical_object_id(segments)}"


@self_view_router.post("/my-permissions")
async def list_my_permissions(*, context: AuthzContextDep, resolver: ResolverDep, body: MyPermissionsBatchRequest) -> MyPermissionsBatchResponse:
    """Tell the caller which `can_*` actions it holds on each of many objects.

    An item names a table or namespace by its name, with its `uuid` to ask about a dropped one, or a warehouse, project or
    classification label by its id, and the actions to answer: all of them when it names none. Each action is false on an
    object you may not see (`can_get_metadata`) and on a name or uuid the catalog records no
    object under, so the answer does not tell the two apart. An action answered true can still be refused for the state of
    the object: a deactivated warehouse refuses everything beneath it but a revoke of access.

    One request asks about at most 1000 pairs of action and object, where the check that you may see an object counts as
    one pair unless you ask for it yourself, and about at most 100 tables and namespaces. Refused with 400 (code 13) past
    either limit, and for an unknown action, a malformed name or a `uuid` on another kind; 401 when not signed in, 406 where
    authorization is off, and 503 when a store does not answer.
    """
    client = decisions.require_fga(context.settings, context.client, feature="permission self-view")
    if context.token is None:
        raise UnauthenticatedError("the permission self-view needs an authenticated caller")
    asked: list[tuple[str, ...]] = []
    for item in body.items:
        defined = _can_relations(item.kind)
        if item.relations is not None and (unknown := sorted(set(item.relations) - set(defined))):
            raise InvalidInputError(f"{', '.join(map(repr, unknown))} is not a can_* relation on {item.kind}")
        if item.uuid is not None and item.kind not in UUID_KEYED:
            raise InvalidInputError(f"a uuid names a table or a namespace, and {item.id!r} is asked as a {item.kind}")
        asked.append(tuple(item.relations) if item.relations is not None else defined)
    # Each object's visibility is asked too, so it counts: the limit is the most checks one request sends at once.
    pairs = sum(len({*relations, _VISIBLE_BY}) for relations in asked)
    if pairs > MOST_SELF_VIEW_QUESTIONS:
        raise InvalidInputError(
            f"the items ask {pairs} (relation, object) pairs, each object's visibility among them; one request asks at most {MOST_SELF_VIEW_QUESTIONS}"
        )
    # A namespace costs a read of the store, and so does a table no settled row holds, so they are counted before any is
    # resolved, and resolved one after another: a request then holds one thread of the pool at a time.
    if (named := sum(item.kind in ("table", "namespace") for item in body.items)) > MOST_TABLES_IN_A_BATCH:
        raise InvalidInputError(f"one request names at most {MOST_TABLES_IN_A_BATCH} tables and namespaces, and this one names {named}")
    named_as = [_asked_segments(item) for item in body.items]
    await resolver.read_settled_tables([segments for item, segments in zip(body.items, named_as, strict=True) if item.kind == "table"])
    objects = [await _asked_object(resolver, item, segments) for item, segments in zip(body.items, named_as, strict=True)]
    subject = fga_ids.user_object(context.token.subject)
    questions = [_SelfQuestion(obj=obj, relations=relations, visible_by=_VISIBLE_BY) for obj, relations in zip(objects, asked, strict=True)]
    verdicts = await _permissions_of(client, subject, questions)
    return MyPermissionsBatchResponse(
        results=[
            ObjectPermissions(kind=item.kind, id=item.id, uuid=item.uuid, permissions=permissions)
            for item, permissions in zip(body.items, verdicts, strict=True)
        ]
    )


def _graph_node(node_id: str) -> GraphNode:
    """The node of `<type>:<rest>`, labelled `<rest>`."""
    fga_type, _, rest = node_id.partition(":")
    return GraphNode(id=node_id, type=fga_type or "unknown", label=rest or node_id)


async def _access_graph(context: AuthzContext, *, resolver: Resolver, fga_type: str, id: str) -> AccessGraphResponse:
    """The object, every subject granted a relation on it directly, and what contains it, audited."""
    client = decisions.require_fga(context.settings, context.client, feature="access graph")
    segments = parse_identifier(id)
    obj, name = await _target(resolver, fga_type, segments)
    subject = caller_subject(context.token)
    try:
        tuples = await fga_reads.read_object_tuples(client, obj)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_GRAPH, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    nodes: dict[str, GraphNode] = {obj: _graph_node(obj)}
    edges: list[GraphEdge] = []
    for t in tuples:
        # A `child` tuple names something inside the object, which neither holds a grant on it nor contains it.
        if t.relation in scoped_grants.HELD_BY_NOBODY or t.relation == "child":
            continue
        nodes.setdefault(t.user, _graph_node(t.user))
        # A container's tuple names the container as its user, so that edge is drawn from the object to it.
        if t.relation in ("parent", "project"):
            edges.append(GraphEdge(source=obj, target=t.user, relation=t.relation, since=t.since))
        else:
            edges.append(GraphEdge(source=t.user, target=obj, relation=t.relation, since=t.since, expires_at=scoped_grants.end_of(t)))
    audit(AuditAction.ACCESS_GRAPH, AuditOutcome.SUCCESS, subject=subject, resource=obj)
    return AccessGraphResponse(object=obj, name=name, nodes=list(nodes.values()), edges=edges)


@table_router.post("/{id}/access/graph")
async def graph_table_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessGraphResponse:
    """Return the table's direct grants and the namespace that contains it, as a graph.

    An edge runs from a subject to the table for a grant, and from the table to its container. Ask again on the container
    for what is inherited. Requires `can_review_access`. Refused with 404 (code 4) for no such table or one the caller
    cannot see, or with 403 (code 15) where the caller sees nothing above it, 406 where authorization is off, and 503
    when the authorization service does not answer.
    """
    return await _access_graph(context, resolver=resolver, fga_type="table", id=id)


@namespace_router.post("/{id}/access/graph")
async def graph_namespace_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
) -> AccessGraphResponse:
    """Return the namespace's direct grants and the namespace or warehouse that contains it, as a graph.

    An edge runs from a subject to the namespace for a grant, and from the namespace to its container. Ask again on the
    container for what is inherited. Requires `can_review_access`. Refused with 404 (code 1) for no such namespace or one
    the caller cannot see, or with 403 (code 15) where the caller sees nothing above it, 406 where authorization is off,
    and 503 when the authorization service does not answer.
    """
    return await _access_graph(context, resolver=resolver, fga_type="namespace", id=id)


@warehouse_router.post("/{id}/access/check", dependencies=[Depends(require_warehouse_review)])
async def check_warehouse_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep, body: AccessCheckRequest) -> AccessCheckResponse:
    """Tell whether `user` holds `relation` on the warehouse.

    Requires `can_read_assignments`. `relation` is a `can_*` action of a warehouse, and any other is refused with 400
    (code 13). A role's assignees (`role:<id>#assignee`) are answered for one assignee who holds nothing else. Refused
    with 406 where authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_check(context, resolver=resolver, fga_type="warehouse", id=id, body=body)


@warehouse_router.post("/{id}/access/graph", dependencies=[Depends(require_warehouse_review)])
async def graph_warehouse_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep) -> AccessGraphResponse:
    """Return the warehouse's direct grants and its project, as a graph.

    An edge runs from a subject to the warehouse for a grant, and from the warehouse to its project. Requires
    `can_read_assignments`. Refused with 406 where authorization is off, and 503 when the authorization service does not
    answer.
    """
    return await _access_graph(context, resolver=resolver, fga_type="warehouse", id=id)


@project_router.post("/{id}/access/check", dependencies=[Depends(require_project_review)])
async def check_project_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep, body: AccessCheckRequest) -> AccessCheckResponse:
    """Tell whether `user` holds `relation` on the project.

    Requires `can_read_assignments`, which the project's security admins hold. `relation` is a `can_*` action of a
    project, and any other is refused with 400 (code 13). A role's assignees (`role:<id>#assignee`) are answered for one
    assignee who holds nothing else. Refused with 406 where authorization is off, and 503 when the authorization service
    does not answer.
    """
    return await _access_check(context, resolver=resolver, fga_type="project", id=id, body=body)


@project_router.post("/{id}/access/graph", dependencies=[Depends(require_project_review)])
async def graph_project_access(*, id: str, context: AuthzContextDep, resolver: ResolverDep) -> AccessGraphResponse:
    """Return the project's direct grants, its admins and members included, as a graph.

    An edge runs from a subject to the project. Requires `can_read_assignments`, which the project's security admins hold.
    Refused with 406 where authorization is off, and 503 when the authorization service does not answer.
    """
    return await _access_graph(context, resolver=resolver, fga_type="project", id=id)


#: The subject of the tuple that stores managed access as switched on. It grants nobody anything: only the model's
#: `managed_access_inheritance` reads it.
_MANAGED_ACCESS_SUBJECT = "user:*"


async def _read_managed_access(client: OpenFgaClient | None, settings: FgaSettings, resolver: Resolver, *, fga_type: str, id: str) -> ManagedAccessResponse:
    """Whether managed access is on; false where authorization is off."""
    segments = parse_identifier(id)
    if (client := decisions.wired(settings, client)) is None:
        return ManagedAccessResponse(object=f"{fga_type}:{fga_ids.canonical_object_id(segments)}", managed_access=False)
    obj, name = await _target(resolver, fga_type, segments)
    tuples = await fga_reads.read_object_tuples(client, obj)
    return ManagedAccessResponse(object=obj, name=name, managed_access=any(t.object == obj and t.relation == "managed_access" for t in tuples))


@namespace_router.post("/{id}/managed-access/describe")
async def get_namespace_managed_access(*, id: str, client: FgaClientDep, settings: SettingsDep, resolver: ResolverDep) -> ManagedAccessResponse:
    """Tell whether managed access is on for the namespace: whether owners beneath it have lost the right to grant.

    Requires `can_get_metadata`. Answers for this namespace's own setting, and not for one inherited from above. False
    where authorization is off. Refused with 404 (code 1) for no such namespace, and 503 when the authorization service
    does not answer.
    """
    return await _read_managed_access(client, settings, resolver, fga_type="namespace", id=id)


@warehouse_router.post("/{id}/managed-access/describe")
async def get_warehouse_managed_access(
    *,
    id: str,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
) -> ManagedAccessResponse:
    """Tell whether managed access is on for the warehouse: whether owners in it have lost the right to grant.

    Requires `can_get_metadata`. The identity that applies git's declaration reads it too, on a warehouse git declares.
    False where authorization is off. Refused with 503 when the authorization service does not answer.
    """
    warehouse_id = fga_ids.canonical_object_id(parse_identifier(id))
    obj, standing = fga_ids.warehouse_object(warehouse_id), partial(hierarchy.standing_warehouse, database, warehouse_id)
    doors = [decisions.Right(relation="can_get_metadata", obj=obj)]
    await admit_read(context, obj=obj, doors=doors, verb=DECLARES_WAREHOUSES, standing=standing)
    return await _read_managed_access(context.client, context.settings, resolver, fga_type="warehouse", id=id)


async def _set_managed_access(
    context: AuthzContext,
    *,
    announcer: Announcer,
    resolver: Resolver,
    fga_type: str,
    id: str,
    enabled: bool,
) -> ManagedAccessResponse:
    """Switch managed access on or off; a repeat changes nothing."""
    client = decisions.require_fga(context.settings, context.client, feature="managed access")
    segments = parse_identifier(id)
    obj, name = await _target(resolver, fga_type, segments)
    actor = caller_subject(context.token)
    tup = fga_writes.ClientTuple(user=_MANAGED_ACCESS_SUBJECT, relation="managed_access", object=obj)

    told = announcing.grant_announcement(tup, action="grant_added" if enabled else "grant_revoked", actor=actor_of(context.token), object_name=name)
    async with announcer.announcing(door="managed_access_set", target=obj, announcements=[told]) as filing:
        already = any(t.object == obj and t.relation == "managed_access" for t in await fga_reads.read_object_tuples(client, obj))
        if enabled and not already:
            await fga_writes.write_tuples(client, [tup], actor=actor, origin="grant_api")  # noqa: TID251
        elif not enabled and already:
            await fga_writes.delete_tuples(client, [tup], actor=actor, origin="grant_api")  # noqa: TID251
        audit(AuditAction.MANAGED_ACCESS_SET, AuditOutcome.SUCCESS, subject=actor, resource=obj, enabled=enabled)
        if enabled != already:
            await filing.send(told)
    return ManagedAccessResponse(object=obj, name=name, managed_access=enabled)


@namespace_router.post("/{id}/managed-access/set")
async def set_namespace_managed_access(
    *, id: str, context: AuthzContextDep, announcer: AnnouncerDep, resolver: ResolverDep, body: ManagedAccessRequest
) -> ManagedAccessResponse:
    """Switch managed access on or off for everything beneath the namespace.

    While it is on, owners of what lies beneath keep their data and may no longer grant access to it, nor may a holder of
    `pass_grants` there. A holder of `manage_grants` on this namespace or above still may. Requires
    `can_set_managed_access`, which an owner of this namespace lacks while managed access is on above it. Refused with
    404 (code 1) for no such namespace or one the caller cannot see, or with 403 (code 15) where the caller sees nothing
    above it, 406 where authorization is off, and 503 when the authorization service does not answer. A repeat changes
    nothing.
    """
    return await _set_managed_access(context, announcer=announcer, resolver=resolver, fga_type="namespace", id=id, enabled=body.enabled)


@warehouse_router.post("/{id}/managed-access/set")
async def set_warehouse_managed_access(
    *, id: str, context: AuthzContextDep, announcer: AnnouncerDep, resolver: ResolverDep, database: DatabaseDep, body: ManagedAccessRequest
) -> ManagedAccessResponse:
    """Switch managed access on or off for the warehouse and everything in it.

    While it is on, the warehouse's owners and the owners of what is in it keep their data and may no longer grant access,
    nor may a holder of `pass_grants`. A holder of `manage_grants` and the project's admins still may, and only they can
    switch it off.

    Requires `can_set_managed_access`. While git declares the warehouse, only a caller with `can_declare_warehouses` on the
    estate may switch it, and everybody else is refused with 403. Refused with 406 where authorization is off, and 503 when
    the authorization service does not answer. A repeat changes nothing.
    """
    warehouse_id = fga_ids.canonical_object_id(parse_identifier(id))
    obj = fga_ids.warehouse_object(warehouse_id)

    async def may_set() -> None:
        await door_gates.require_relation(context, relation="can_set_managed_access", obj=obj)

    record = await hierarchy.standing_warehouse(database, warehouse_id)
    await admit_change(context, manager=None if record is None else record.managed_by, obj=obj, verb=DECLARES_WAREHOUSES, at_its_door=may_set)
    return await _set_managed_access(context, announcer=announcer, resolver=resolver, fga_type="warehouse", id=id, enabled=body.enabled)
