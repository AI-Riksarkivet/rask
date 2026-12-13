"""Who belongs to one TENANT — read, grant, revoke. (P6)

The gap this closes was the only one in the tenancy audit that blocked real users. ``type project``
has had ``admin``/``member`` rungs and a whole cascade built on them since the beginning, and
exactly two things in the estate could write them: ``seed_project_admin`` at create time, and
``POST /management/v1/access/tuples`` — the raw tuple editor, which is estate-admin gated. So the person who
created a project, and holds ``admin`` on it, could not invite a single colleague into it.

The per-object grant surface does not substitute: ``access.py`` hands out the data-plane rungs a ``can_grant_<rung>``
gates, and leaves the project's ``admin`` and ``member`` to this door (``access._MEMBERS_DOOR_RUNGS``).

Deliberately NOT a generalization of ``access.py``. That surface is keyed on the data-plane rungs and
should stay that way; this one writes ``admin``/``member`` on exactly one project object.

Three routes: an idempotent grant, a revoke that refuses to remove the last administrator, and "revoking what is
not there is a no-op, not a 404".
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

#: The tenant id shape, matching ``CONTROL_ID_RE`` (``core/identifiers.py``) — DNS-safe, 3–63 chars.
#: Restated as a ``Path`` pattern so a malformed id is a 400 at the boundary rather than a 404 from a
#: registry lookup on a name that could never have existed.
ProjectId = Annotated[str, Path(min_length=3, max_length=63, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")]

#: Losing the last one strands the tenant: nobody inside it could grant, and ``can_administer`` also
#: gates DELETE, so it could be neither administered nor retired without estate intervention. Refusing
#: is what makes ``can_grant_admin: admin`` safe: lock-out protection, the reason a tenant may govern its own admins.
ADMINISTRATIVE: frozenset[str] = frozenset({"admin"})


def _user_string(raw: str) -> str:
    """``gina`` -> ``user:gina``; an object of a model type (``role:…#assignee``) passes through (`fga_ids.grantee_object`)."""
    return fga_ids.grantee_object(raw)


async def _members(database: Database, tuples: Iterable[fga_writes.ClientTuple], obj: str) -> MemberList:
    """The membership rungs, filtered out of every tuple on the object (``admin_revision`` is bookkeeping), each marked
    by whether the declaring identity granted it."""
    gits = await declared_grants.granted_on(database, obj)
    return MemberList(
        members=[
            Member(user=t.user, relation=t.relation, managed_by="git" if (t.user, t.relation) in gits else "self")
            for t in tuples
            if t.object == obj and t.relation in GRANTABLE
        ]
    )


def _client_or_conflict(client: OpenFgaClient | None, settings: FgaSettings) -> OpenFgaClient:
    """The FGA client, or a clear refusal. Membership IS tuples — with authz off there is nothing to
    write, and pretending otherwise would report a grant that never happened.

    Its own message rather than ``decisions.require_fga``'s pair: this door answers 503 for BOTH legs
    (off and unwired) on purpose — see the note below — where the access surface answers 406 Unsupported for off.
    """
    if not settings.fga_enabled or client is None:
        # 503, not the 409 this used to be: membership IS tuples, so authz-off is the service being
        # UNAVAILABLE for the operation, not a conflict with anything — and access.py already answers
        # a 5xx for the identical condition. Two doors, one status.
        raise ServiceUnavailableError("authorization is not configured on this deployment — tenant membership is unavailable")
    return client


@management_router.get("/{project_id}/members")
async def list_members(*, project_id: ProjectId, context: AuthzContextDep, database: DatabaseDep) -> MemberList:
    """Who holds which rung directly on this tenant — gated on ``can_read_assignments``, and read by the declaring
    identity, which hands these rungs out here (ADR 0235 §8) and compares them with what git declares.

    DIRECT grants only. A person who holds a rung through a role is not listed: the role is, and it is revoked
    here; who is in it is the role's assignees door.
    """
    obj = fga_ids.project_object(project_id)
    if not await _as_declaring(context, project_id=project_id):
        await door_gates.require_relation(context, relation="can_read_assignments", obj=obj)
    if (client := decisions.wired(context.settings, context.client)) is None:
        # Authz off (local dev): there are no tuples, and an empty list is the honest answer. Inventing
        # names here would put people in front of someone who never granted them.
        return MemberList(members=[])
    tuples = await fga_reads.read_object_tuples(client, obj)
    return await _members(database, tuples, obj)


async def _as_declaring(context: AuthzContext, *, project_id: str) -> bool:
    """Whether the caller acts on the project's rungs as the declaring identity, audited when it does.

    Raises:
        ServiceUnavailableError: OpenFGA could not decide.
        UnauthenticatedError: Nobody is signed in.
    """
    if not await grant_authority.declares_grants(context, "project", [project_id]):
        return False
    # The relation is held on the estate root, so that is the resource the decision names; the project rides beside it.
    root = context.settings.fga_root_object
    on = fga_ids.project_object(project_id)
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=grant_authority.DECLARE_GRANTS, subject=caller_subject(context.token), resource=root, on=on)
    return True


async def _admitted(context: AuthzContext, *, relation: str, project_id: str) -> bool:
    """Admit a change of ``relation`` on the project; whether the caller makes it as the declaring identity, whose
    change is git's (``catalog.api.declared_grants``), rather than by the rung's own gate.

    Raises:
        PermissionDeniedError: The caller is neither.
        ServiceUnavailableError: OpenFGA could not decide.
        UnauthenticatedError: Nobody is signed in.
    """
    if await _as_declaring(context, project_id=project_id):
        return True
    await door_gates.require_relation(context, relation=f"can_grant_{relation}", obj=fga_ids.project_object(project_id))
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
    """Grant one tenant rung to one subject — gated PER RUNG (``can_grant_admin`` / ``can_grant_member``).

    A role is granted only on its own project: one another project owns is refused 400 (code 13), as every grant door
    refuses it (:func:`grant_authority.refuse_a_cross_tenant_role_grant`), since that project's security admins decide who is
    in it ([[LH-557]]).

    Idempotent: re-granting what someone already holds is a no-op. That is not an optimisation — an
    OpenFGA Write is transactional and REJECTS an existing tuple, so without the read this would 400
    on the second call. An ``admin`` is granted in one Write with the project's ``admin_revision``
    (:func:`project_admins.confer`), since it changes who administers the project.

    The declaring identity is admitted in place of the rung's own gate (ADR 0235 §8) and may not name itself. A rung it
    grants is recorded as git's; one somebody already held is recorded as one it did not write, which its revoke leaves.
    \f

    Raises:
        PermissionDeniedError: The caller may not grant the rung.
        InvalidInputError: The subject is a role another project owns.
        ProjectNotFoundError: The project went since the gate read it; nothing was granted.
        ConcurrentModificationError: The project's administration changed under both of an ``admin`` grant's reads, or
            the project's delete has started.
        ServiceUnavailableError: OpenFGA did not answer; nothing was granted.
    """
    obj = fga_ids.project_object(project_id)
    declaring = await _admitted(context, relation=payload.relation, project_id=project_id)
    wired = _client_or_conflict(context.client, context.settings)
    user = fga_ids.require_a_named_issuer(_user_string(payload.user), context.settings.named_idp_ids)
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
    # TELL THE PERSON, filed before the write so a door failing after it still does ([[LH-576]]). Only a grant that
    # changes the store is announced: a re-grant is a no-op there, and an announcement of an unchanged state would put a
    # row in someone's inbox for something that did not happen.
    told = announcing.grant_announcement(tup, action="grant_added", actor=actor_of(context.token))
    async with announcer.announcing(door="member_grant", target=obj, announcements=[told]) as filing:
        # Written while the grant holds the project's row, so no delete of the project ends it meanwhile (`row_holds`). A
        # take-back revokes only the tuple this grant wrote, on a project no longer standing as held, so it needs no
        # last-admin guard, and the `admin_revision` it moved is bookkeeping no grant reads.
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
    resolver: ResolverDep,
    database: DatabaseDep,
) -> MemberList:
    """Revoke one tenant rung — gated identically to granting it.

    REFUSES the last administrator: an ``admin`` after whose removal the project's ``admin`` tuples reach no
    person, directly or through a role (:func:`project_admins.withdraw`). That leaves a tenant nobody inside can
    administer, grant on, or delete — recoverable only by estate intervention, which is exactly the state the API
    exists to avoid. Named rather than discovered later.

    Revoking a rung that is not there is a no-op, not a 404: the caller asked for a state and that
    state already holds.

    The declaring identity's revoke removes a rung it wrote and no other (ADR 0235 §8): a rung granted at this door
    stays, its record dropped where the identity had asked for it, and the last-administrator rule refuses the
    identity as it refuses anyone. A rung it recorded that anybody else revokes here is no longer its own.
    \f

    Raises:
        PermissionDeniedError: The caller may not revoke this rung on the project.
        ConcurrentModificationError: The rung is the project's last administrator, or authorization is unwired.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    obj = fga_ids.project_object(project_id)
    declaring = await _admitted(context, relation=payload.relation, project_id=project_id)
    wired = _client_or_conflict(context.client, context.settings)
    user = _user_string(payload.user)
    actor = caller_subject(context.token)

    tup = fga_writes.ClientTuple(user=user, relation=payload.relation, object=obj)
    granted = GrantedTuple(client=wired, tuple=tup, actor=actor)
    # The record of a rung this revoke ends is settled as the identity's own revoke, or as one anybody else took away.
    forget = declared_grants.revoked if declaring else declared_grants.taken_away
    if declaring and await declared_grants.wrote(database, tup) is not True:
        # A rung it never asked for, or one it found granted at this door, is not its to take: the second's record goes.
        await declared_grants.let_go(database, tup)
        return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
    if payload.relation not in ADMINISTRATIVE:
        existing = await fga_reads.read_object_tuples(wired, obj)
        if not any(t.object == obj and t.relation == payload.relation and t.user == user for t in existing):
            await forget(database, granted)
            return await _members(database, existing, obj)
    # THE SHARPER HALF. After this the subject can no longer see the project, so no visibility-gated
    # feed could ever tell them — which is precisely why the control lane runs no visibility check and
    # why being NAMED is the targeting. Unannounced, losing tenant access is discovered as a 403 in the
    # middle of work, the failure this lane exists to end; so it is filed before the revoke, and a door that
    # fails after the revoke still tells them ([[LH-576]]). A no-op revoke announces nothing.
    told = announcing.grant_announcement(tup, action="grant_revoked", actor=actor_of(context.token))
    async with announcer.announcing(door="member_revoke", target=obj, announcements=[told]) as filing:
        removed = True
        if payload.relation in ADMINISTRATIVE:
            removed = bool(await project_admins.withdraw(wired, [tup], actor=actor, origin="grant_api"))
        else:
            await fga_writes.delete_tuples(wired, [tup], actor=actor, origin="grant_api")  # noqa: TID251
        # Whether this call removed the tuple or found it gone, the record follows what the store holds.
        await forget(database, granted)
        if not removed:
            return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
        audit(AuditAction.PROJECT_MEMBER_REVOKE, AuditOutcome.SUCCESS, subject=actor, resource=obj, grantee=user, relation=payload.relation)
        await filing.send(told)
    return await _members(database, await fga_reads.read_object_tuples(wired, obj), obj)
