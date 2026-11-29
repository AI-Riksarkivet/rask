"""A project's roles: mint, list, read, end, and decide who is in one ([[LH-557]]).

A role is the estate's one group: ``role:<uuid>#assignee`` is a subject every grant door takes, so access is granted to
a persona rather than person by person, and a grant to a role reaches each of its assignees (the model resolves it).
A role lives under its project, the tenant the model scopes it to, and what a role is granted goes through the
per-object grant doors as any subject's does.

Who may do what is the model's (``model.fga``): ``can_create_role`` (the project's ``role_creator``), ``can_list_roles``
and a role's ``can_read`` (the project's members and security admins), and a role's ``can_manage_assignees`` and
``can_delete`` (the project's ``security_admin``). A refusal answers the missing project's or role's 404, so no door
tells a caller which ids exist (the rule the project and warehouse doors keep). A name is judged before anything is
asked, since a malformed name tells nothing about the project.

An assignee is a principal or another standing role of the same project; anything else is refused 400 (code 13). Three
rules keep a change of who is in a role from raising anyone's access past what its caller could grant:

* No assignment raises the caller's own access: assigning themselves, or a role they are in, is refused 403 unless they
  already hold the role (:func:`grant_authority.refuse_self_elevation`, the grant doors' own separation of duties).
* While a project's ``admin`` reaches the role, held by it or by a role it is nested beneath however deep, changing who
  is in it asks ``can_grant_admin`` on that project, the rung the members door asks to make an admin, so a security
  admin makes and unmakes no admin through a role ([[LH-597]]). Ending such a role asks it too.
* No change empties the chain a project's ``admin`` reaches its people through: removing the last person it reaches,
  or ending a role it reaches them through, is refused 409 (code 14), as the members door keeps a project administered
  ([[LH-434]]).
"""

import logging
import uuid
from typing import TYPE_CHECKING

from fastapi import APIRouter, status
from lance_namespace import InvalidInputError, NamespaceAlreadyExistsError, PermissionDeniedError, TableNotFoundError

from catalog.api import announcing
from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import decisions, door_gates, grant_authority
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep
from catalog.api.security import actor_of
from catalog.api.v1.endpoints.members import ProjectId
from catalog.core.identifiers import require_names
from catalog.schemas import AssigneeRequest, Role, RoleCreateRequest, RoleDeleted, RoleList, RoleRecord
from catalog.services import project_admins, role_grants, roles
from catalog.services import projects as project_registry
from catalog.services.owed_control import owe_control
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient

    from lakehouse.database import Database


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/projects", tags=["roles"])


async def _project_gate(*, context: AuthzContext, database: Database, project_id: str, relation: str) -> OpenFgaClient:
    """The client, once the caller holds ``relation`` on an existing ``project_id``; else the missing project's 404."""
    try:
        await door_gates.require_relation(context, relation=relation, obj=fga_ids.project_object(project_id))
    except PermissionDeniedError as exc:
        raise TableNotFoundError(f"project not found: {project_id}") from exc
    async with database.reading() as session:
        registered = await project_registry.get_project(session, project_id)
    if registered is None:
        raise TableNotFoundError(f"project not found: {project_id}")
    return decisions.require_fga(context.settings, context.client, feature="roles")


async def _role_gate(*, context: AuthzContext, database: Database, project_id: str, role_id: uuid.UUID, relation: str) -> tuple[OpenFgaClient, RoleRecord]:
    """The client and the role, once the caller holds ``relation`` on standing role ``role_id`` of ``project_id``; else
    the missing role's 404."""
    missing = TableNotFoundError(f"role not found: {role_id}")
    try:
        await door_gates.require_relation(context, relation=relation, obj=roles.role_object(role_id))
    except PermissionDeniedError as exc:
        raise missing from exc
    async with database.reading() as session:
        role = await roles.read_role(session, project_id, role_id)
    if role is None:
        raise missing
    return decisions.require_fga(context.settings, context.client, feature="roles"), role


async def _assignees(client: OpenFgaClient, role_id: uuid.UUID) -> list[str]:
    obj = roles.role_object(role_id)
    return sorted(t.user for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj and t.relation == roles.ASSIGNEE)


@management_router.post("/{project_id}/roles", status_code=status.HTTP_201_CREATED)
async def create_role(
    *,
    project_id: ProjectId,
    body: RoleCreateRequest,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> Role:
    """Mint a role in the project, gated on ``can_create_role``: its ``project`` edge, then its row.

    A name a standing role of the project holds is refused 409 (code 2). The edge is written first, and removed again
    when the row is not written, so a role is listed only once it can be governed; an edge left by a request that died
    between the two, or whose insert's outcome is unknown, names a uuid no row holds, which grants nothing. The role
    starts with no assignee: filling it is the security admins' (``can_manage_assignees``), a different authority from
    minting it.
    \f

    Raises:
        InvalidInputError: The name is not a name (ADR 0173 §4).
        TableNotFoundError: The project is absent, or its caller may not create a role in it.
        NamespaceAlreadyExistsError: A standing role of the project holds the name.
    """
    require_names([body.name])
    wired = await _project_gate(context=context, database=database, project_id=project_id, relation="can_create_role")
    actor = caller_subject(context.token)
    role_id = uuid.uuid4()
    obj = roles.role_object(role_id)
    edge = fga_writes.ClientTuple(user=fga_ids.project_object(project_id), relation="project", object=obj)
    await fga_writes.write_tuples(wired, [edge], actor=actor, origin="create")  # noqa: TID251
    try:
        async with database.writing() as session:
            record = await roles.create_role(session, role_id=role_id, project=project_id, name=body.name, description=body.description, created_by=actor)
            # Owed with the role's row, so the role and its announcement commit together or not at all.
            owed = (
                await owe_control(
                    control,
                    session,
                    action="role_created",
                    object_type="role",
                    object_id=obj,
                    actor=actor_of(context.token),
                    extra={"project": project_id, "name": record.name},
                )
                if record is not None
                else None
            )
    except CommitOutcomeUnknownError:
        raise
    except BaseException:
        await fga_writes.delete_tuples(wired, [edge], actor=actor, origin="create")  # noqa: TID251
        raise
    if record is None:
        await fga_writes.delete_tuples(wired, [edge], actor=actor, origin="create")  # noqa: TID251
        raise NamespaceAlreadyExistsError(f"project {project_id!r} already holds a role named {body.name!r}")
    audit(AuditAction.ROLE_CREATE, AuditOutcome.SUCCESS, subject=actor, resource=obj, project=project_id, name=record.name)
    await control.send(owed)
    return Role(**record.model_dump(), assignees=[])


@management_router.get("/{project_id}/roles")
async def list_roles(*, project_id: ProjectId, context: AuthzContextDep, database: DatabaseDep) -> RoleList:
    """The project's standing roles, ordered by name, gated on ``can_list_roles``; a role's assignees are its own read."""
    await _project_gate(context=context, database=database, project_id=project_id, relation="can_list_roles")
    async with database.reading() as session:
        records = await roles.list_roles(session, project_id)
    return RoleList(roles=[Role(**record.model_dump()) for record in records])


@management_router.get("/{project_id}/roles/{role_id}")
async def get_role(*, project_id: ProjectId, role_id: uuid.UUID, context: AuthzContextDep, database: DatabaseDep) -> Role:
    """One role and its direct assignees, gated on the role's ``can_read``."""
    wired, role = await _role_gate(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_read")
    return Role(**role.model_dump(), assignees=await _assignees(wired, role.id))


@management_router.delete("/{project_id}/roles/{role_id}")
async def delete_role(
    *,
    project_id: ProjectId,
    role_id: uuid.UUID,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
) -> RoleDeleted:
    """End a role, gated on its ``can_delete``, and on the project's ``can_grant_admin`` while the project's ``admin``
    reaches the role: every tuple naming it and on it, and its row (:func:`role_grants.end_role`).

    Refused 409 (code 14) while ending it would leave a project whose ``admin`` reaches nobody, before anything is revoked. An
    ending that fails part-way leaves the role listed and deletable, so calling the door again finishes it, and what it
    took is announced though the ending failed after it ([[LH-576]]).
    \f

    Raises:
        TableNotFoundError: The role is absent, or its caller may not delete it.
        ConcurrentModificationError: Ending it would strand a project.
    """
    wired, role = await _role_gate(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_delete")
    actor, announced = caller_subject(context.token), actor_of(context.token)
    ending = await announcing.role_ending(wired, role, actor=announced, reason="role_deleted")
    async with announcer.announcing(door="delete_role", target=roles.role_object(role.id), announcements=ending.announcements()) as filing:
        removed, owed = await role_grants.end_role(
            wired, role, database=database, actor=actor, permit=_admin_grant(context=context, role=role), owe=ending.owing(filing)
        )
        audit(AuditAction.ROLE_DELETE, AuditOutcome.SUCCESS, subject=actor, resource=roles.role_object(role.id), project=project_id, removed=len(removed))
        await ending.send(filing, removed, owed=owed, actor=announced, reason="role_deleted")
    return RoleDeleted(role=role, tuples_revoked=len(removed))


async def _assignee(*, database: Database, role: RoleRecord, raw: str) -> str:
    """The OpenFGA user ``raw`` names as an assignee of ``role``: a principal, or another standing role of its project."""
    user = fga_ids.grantee_object(raw)
    if user.startswith("user:"):
        return user
    nested, _, relation = user.partition("#")
    if not nested.startswith("role:") or relation != roles.ASSIGNEE:
        raise InvalidInputError(f"{raw!r} is neither a principal nor a role's assignees ('role:<id>#assignee')")
    nested_id = nested.removeprefix("role:")
    if nested_id == str(role.id):
        raise InvalidInputError(f"role {role.name!r} cannot be its own assignee")
    async with database.reading() as session:
        nested_role = await roles.read_role(session, role.project, nested_id)
    if nested_role is None:
        raise InvalidInputError(f"{raw!r} is not a role of project {role.project!r}")
    return user


def _admin_grant(*, context: AuthzContext, role: RoleRecord) -> project_admins.Permit:
    """Asks ``can_grant_admin`` on each project whose ``admin`` reaches ``role``; a refusal answers the missing role's
    404, as the role's own gate does."""

    async def permit(projects: list[str]) -> None:
        try:
            for project in projects:
                await door_gates.require_relation(context, relation="can_grant_admin", obj=project)
        except PermissionDeniedError as exc:
            raise TableNotFoundError(f"role not found: {role.id}") from exc

    return permit


@management_router.put("/{project_id}/roles/{role_id}/assignees")
async def assign_role(
    *,
    project_id: ProjectId,
    role_id: uuid.UUID,
    body: AssigneeRequest,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
) -> Role:
    """Assign one principal or standing role of the project to the role, gated on its ``can_manage_assignees``, and on
    the project's ``can_grant_admin`` while the project's ``admin`` reaches the role. Idempotent.

    The assignment is one Write with the project's ``admin_revision`` (:func:`project_admins.confer`), judged on the
    read that found whether ``admin`` reaches the role.
    \f

    Raises:
        TableNotFoundError: The role is absent, or its caller may not manage its assignees.
        InvalidInputError: The assignee is the role itself, neither a principal nor a role, or no standing role of the project.
        PermissionDeniedError: The assignment would raise the caller's own access.
        ConcurrentModificationError: Who administers the project changed under both of the assignment's reads.
    """
    wired, role = await _role_gate(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees")
    user = await _assignee(database=database, role=role, raw=body.user)
    obj = roles.role_object(role.id)
    if context.token is not None:
        await grant_authority.refuse_self_elevation(wired, user=context.token.subject, grantee=user, relation=roles.ASSIGNEE, obj=obj)
    actor = caller_subject(context.token)
    tup = fga_writes.ClientTuple(user=user, relation=roles.ASSIGNEE, object=obj)
    told = announcing.grant_announcement(tup, action="grant_added", actor=actor_of(context.token))
    permit = _admin_grant(context=context, role=role)
    async with announcer.announcing(door="role_assign", target=obj, announcements=[told]) as filing:
        if await project_admins.confer(wired, tup, actor=actor, origin="grant_api", permit=permit):
            audit(AuditAction.ROLE_ASSIGN, AuditOutcome.SUCCESS, subject=actor, resource=obj, project=project_id, grantee=user)
            await filing.send(told)
    return Role(**role.model_dump(), assignees=await _assignees(wired, role.id))


@management_router.delete("/{project_id}/roles/{role_id}/assignees")
async def unassign_role(
    *,
    project_id: ProjectId,
    role_id: uuid.UUID,
    body: AssigneeRequest,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
) -> Role:
    """Remove one assignee from the role, gated as an assignment is; removing one it does not hold is a no-op.

    Refused 409 (code 14) when the project's ``admin`` would reach nobody without it
    (:func:`project_admins.withdraw`, arbitrated by the store as the members door's revoke is).
    \f

    Raises:
        TableNotFoundError: The role is absent, or its caller may not manage its assignees.
        ConcurrentModificationError: The removal would leave the project nobody administers.
    """
    wired, role = await _role_gate(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees")
    user = fga_ids.grantee_object(body.user)
    obj = roles.role_object(role.id)
    actor = caller_subject(context.token)
    tup = fga_writes.ClientTuple(user=user, relation=roles.ASSIGNEE, object=obj)
    told = announcing.grant_announcement(tup, action="grant_revoked", actor=actor_of(context.token))
    permit = _admin_grant(context=context, role=role)
    async with announcer.announcing(door="role_unassign", target=obj, announcements=[told]) as filing:
        if await project_admins.withdraw(wired, [tup], actor=actor, origin="grant_api", permit=permit):
            audit(AuditAction.ROLE_UNASSIGN, AuditOutcome.SUCCESS, subject=actor, resource=obj, project=project_id, grantee=user)
            await filing.send(told)
    return Role(**role.model_dump(), assignees=await _assignees(wired, role.id))
