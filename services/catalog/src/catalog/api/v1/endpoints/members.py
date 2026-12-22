"""The endpoints that list, grant and revoke a project's own `admin` and `member` relations.

The other relations are granted through the endpoints in `access.py`, which refuse these two.
"""

import logging
from collections.abc import Iterable
from contextlib import nullcontext
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Path, status
from lance_namespace import ServiceUnavailableError

from catalog.api import announcing, declared_grants
from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import decisions, door_gates, grant_authority
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import DatabaseDep, ResolverDep
from catalog.api.security import actor_of
from catalog.schemas import GRANTABLE, GrantRequest, Member, MemberList
from catalog.services import project_admins
from catalog.services.row_holds import GrantedTuple, standing_while_granted
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.settings import FgaSettings


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient


logger = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/projects", tags=["members"])

#: A project id, refused with 400 when malformed. Keep the pattern equal to `CONTROL_ID_RE` in `core/identifiers.py`.
ProjectId = Annotated[str, Path(min_length=3, max_length=63, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")]

#: The relations whose last holder is never revoked: without one, nobody inside the project could grant on it or delete it.
ADMINISTRATIVE: frozenset[str] = frozenset({"admin"})


def _user_string(raw: str) -> str:
    """`gina` becomes `user:gina`; a typed subject such as `role:<uuid>#assignee` is kept as it is."""
    return fga_ids.grantee_object(raw)


async def _members(database: Database, tuples: Iterable[fga_reads.StoredTuple], obj: str) -> MemberList:
    """The `admin` and `member` tuples among those on the project, each marked with whether git declares it."""
    gits = await declared_grants.granted_on(database, obj)
    return MemberList(
        members=[
            Member(user=t.user, relation=t.relation, managed_by="git" if (t.user, t.relation) in gits else "self", since=t.since)
            for t in tuples
            if t.object == obj and t.relation in GRANTABLE
        ]
    )


def _require_client(client: OpenFgaClient | None, settings: FgaSettings) -> OpenFgaClient:
    """The OpenFGA client; without one there is nowhere to write a membership.

    Raises:
        ServiceUnavailableError: Authorization is off, or its client is missing.
    """
    if not settings.fga_enabled or client is None:
        raise ServiceUnavailableError("authorization is not configured on this deployment — tenant membership is unavailable")
    return client


@management_router.get("/{project_id}/members")
async def list_members(*, project_id: ProjectId, context: AuthzContextDep, database: DatabaseDep) -> MemberList:
    """Who holds `admin` or `member` directly on the project, and whether git declares each grant.

    Requires `can_read_assignments`, or `can_declare_grants` on the estate. A role is listed as itself; the people in it
    are listed by the role's assignees. The list is empty when authorization is switched off.
    """
    obj = fga_ids.project_object(project_id)
    if not await _as_declaring(context, project_id=project_id):
        await door_gates.require_relation(context, relation="can_read_assignments", obj=obj)
    if (client := decisions.wired(context.settings, context.client)) is None:
        return MemberList(members=[])
    tuples = await fga_reads.read_object_tuples(client, obj)
    return await _members(database, tuples, obj)


async def _as_declaring(context: AuthzContext, *, project_id: str) -> bool:
    """Whether the caller is the identity that applies the grants git declares; audited when it is.

    Raises:
        ServiceUnavailableError: OpenFGA could not decide.
        UnauthenticatedError: Nobody is signed in.
    """
    if not await grant_authority.declares_grants(context, "project", [project_id]):
        return False
    # The relation is held on the estate root, so the audit names the root as the resource and the project beside it.
    root = context.settings.fga_root_object
    on = fga_ids.project_object(project_id)
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=grant_authority.DECLARE_GRANTS, subject=caller_subject(context.token), resource=root, on=on)
    return True


async def _admitted(context: AuthzContext, change: GrantRequest, *, project_id: str) -> bool:
    """Check that the caller may make the change on the project, and answer whether it does so for git.

    Raises:
        PermissionDeniedError: The caller may not grant the relation and does not apply git's grants.
        ServiceUnavailableError: OpenFGA could not decide.
        UnauthenticatedError: Nobody is signed in.
    """
    if await _as_declaring(context, project_id=project_id):
        return True
    grantee = grant_authority.recorded_grantee(change.user)
    await door_gates.require_relation(context, relation=f"can_grant_{change.relation}", obj=fga_ids.project_object(project_id), grantee=grantee)
    return False


@management_router.put("/{project_id}/members", status_code=status.HTTP_200_OK)
async def grant_member(
    *,
    project_id: ProjectId,
    payload: GrantRequest,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
) -> MemberList:
    """Grant `admin` or `member` on the project to a user or a role, and answer the project's members.

    Requires `can_grant_admin` or `can_grant_member`, or `can_declare_grants` on the estate, whose holder may not grant to
    itself. A grant made with `can_declare_grants` is listed as declared by git; one that existed before stays as it was.

    Granting what the subject already holds changes nothing. A role of another project is refused with 400 (code 13),
    because that project decides who is in it, and so is a subject that is neither a user nor a role's assignees
    (`role:<id>#assignee`). Refused with 409 when the project's administrators are being changed by
    another request, or the project is being deleted, and with 404 when it was deleted meanwhile. With authorization
    switched off, or not answering, the answer is 503.
    """
    obj = fga_ids.project_object(project_id)
    declaring = await _admitted(context, payload, project_id=project_id)
    wired = _require_client(context.client, context.settings)
    user = fga_ids.require_a_named_issuer(_user_string(payload.user), context.settings.named_idp_ids)
    grant_authority.refuse_a_subject_the_model_does_not_name(user, fga_type="project", relation=payload.relation)
    actor = caller_subject(context.token)
    if declaring:
        await grant_authority.refuse_self_elevation(wired, user=actor, grantee=user, relation=payload.relation, obj=obj)
    await grant_authority.refuse_a_cross_tenant_role_grant(wired, user, fga_type="project", segments=[project_id], resolver=resolver)

    existing = await fga_reads.read_object_tuples(wired, obj)
    tup = fga_writes.ClientTuple(user=user, relation=payload.relation, object=obj)
    if any(t.object == obj and t.relation == payload.relation and t.user == user for t in existing):
        if declaring:
            await declared_grants.claimed(database, GrantedTuple(client=wired, tuple=tup, actor=actor))
        audit(AuditAction.PROJECT_MEMBER_GRANT, AuditOutcome.SUCCESS, subject=actor, resource=obj, grantee=user, relation=payload.relation)
        return await _members(database, existing, obj)
    # Filed before the write, so that a request failing after it still announces the grant.
    told = announcing.grant_announcement(tup, action="grant_added", actor=actor_of(context.token))
    async with announcer.announcing(door="member_grant", target=obj, announcements=[told]) as filing:
        # The project's row is held while the tuple is written, so the project cannot be deleted in between. If the project
        # went, only this tuple is taken back, and the check for a last administrator does not apply.
        conferred = True
        granted = GrantedTuple(client=wired, tuple=tup, actor=actor)
        async with (
            declared_grants.recorded_first(database, granted) if declaring else nullcontext(),
            standing_while_granted(database, kind="project", object_id=project_id, granted=granted),
        ):
            if payload.relation in ADMINISTRATIVE:
                conferred = await project_admins.confer(wired, tup, actor=actor, origin="grant_api")
            else:
                await fga_writes.write_tuples(wired, [tup], actor=actor, origin="grant_api")  # noqa: TID251
        if not conferred:
            return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
        existing = await fga_reads.read_object_tuples(wired, obj)
        audit(AuditAction.PROJECT_MEMBER_GRANT, AuditOutcome.SUCCESS, subject=actor, resource=obj, grantee=user, relation=payload.relation)
        await filing.send(told)
    return await _members(database, existing, obj)


@management_router.delete("/{project_id}/members", status_code=status.HTTP_200_OK)
async def revoke_member(
    *,
    project_id: ProjectId,
    payload: GrantRequest,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    database: DatabaseDep,
) -> MemberList:
    """Revoke `admin` or `member` on the project from a user or a role, and answer the members left.

    Requires the same permission as granting it. Refused with 409 when it would leave the project without an
    administrator, counting the people who hold `admin` through a role. Revoking what the subject does not hold changes
    nothing. A caller with `can_declare_grants` revokes only what it granted itself; any other grant stays. With
    authorization switched off, or not answering, the answer is 503.
    """
    obj = fga_ids.project_object(project_id)
    declaring = await _admitted(context, payload, project_id=project_id)
    wired = _require_client(context.client, context.settings)
    user = _user_string(payload.user)
    actor = caller_subject(context.token)

    tup = fga_writes.ClientTuple(user=user, relation=payload.relation, object=obj)
    granted = GrantedTuple(client=wired, tuple=tup, actor=actor)
    forget = declared_grants.revoked if declaring else declared_grants.taken_away
    if declaring and await declared_grants.wrote(database, tup) is not True:
        # Somebody else granted it, so the grant stays and only git's record of it goes.
        await declared_grants.let_go(database, tup)
        return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
    if payload.relation not in ADMINISTRATIVE:
        existing = await fga_reads.read_object_tuples(wired, obj)
        if not any(t.object == obj and t.relation == payload.relation and t.user == user for t in existing):
            await forget(database, granted)
            return await _members(database, existing, obj)
    # Filed before the revoke, so that a request failing after it still announces the loss.
    told = announcing.grant_announcement(tup, action="grant_revoked", actor=actor_of(context.token))
    async with announcer.announcing(door="member_revoke", target=obj, announcements=[told]) as filing:
        removed = True
        if payload.relation in ADMINISTRATIVE:
            removed = bool(await project_admins.withdraw(wired, [tup], actor=actor, origin="grant_api"))
        else:
            await fga_writes.delete_tuples(wired, [tup], actor=actor, origin="grant_api")  # noqa: TID251
        await forget(database, granted)
        if not removed:
            return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
        audit(AuditAction.PROJECT_MEMBER_REVOKE, AuditOutcome.SUCCESS, subject=actor, resource=obj, grantee=user, relation=payload.relation)
        await filing.send(told)
    return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
