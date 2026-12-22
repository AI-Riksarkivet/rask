"""The endpoints that create, list, fill, release and delete a project's roles.

A caller who may not act on a project or role is answered the same 404 as for a missing one, so nobody can find out which
exist. A role git declares (ADR 0235) belongs to a declared project and holds only declared roles, so that nobody but the
identity that applies the declaration decides who is in it.
"""

import logging
import uuid
from typing import TYPE_CHECKING, Final

from fastapi import APIRouter, Response, status
from lance_namespace import InvalidInputError, NamespaceAlreadyExistsError, PermissionDeniedError

from catalog.api import announcing
from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import decisions, door_gates, grant_authority
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.authz.hierarchy import ContainerHoldsError
from catalog.api.declared import admit_change, declares
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep
from catalog.api.security import actor_of
from catalog.api.v1.endpoints.members import ProjectId
from catalog.core.identifiers import require_new_name
from catalog.core.not_found import ProjectNotFoundError, RoleNotFoundError
from catalog.schemas import AssigneeRequest, Role, RoleCreateRequest, RoleDeleted, RoleList, RoleRecord
from catalog.services import project_admins, role_grants, roles, subject_tuples
from catalog.services import projects as project_registry
from catalog.services.owed_control import CatalogControl, owe_control
from catalog.services.registries import GIT, Claim, NotDeclaredByGitError
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError


if TYPE_CHECKING:
    from openfga_sdk.client import OpenFgaClient

    from lakehouse.database import Database


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/projects", tags=["roles"])

#: What the identity that applies git's declaration holds on the estate root: one permission for roles, one for grants.
_DECLARES: Final = "can_declare_roles"
_DECLARES_GRANTS: Final = "can_declare_grants"


async def _project_gate(*, context: AuthzContext, database: Database, project_id: str, relation: str) -> OpenFgaClient:
    """The OpenFGA client, for a caller holding `relation` on the project; anybody else gets a missing project's 404."""
    try:
        await door_gates.require_relation(context, relation=relation, obj=fga_ids.project_object(project_id))
    except PermissionDeniedError as exc:
        raise ProjectNotFoundError(f"project not found: {project_id}") from exc
    async with database.reading() as session:
        registered = await project_registry.get_project(session, project_id)
    if registered is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    return decisions.require_fga(context.settings, context.client, feature="roles")


def _project_is_not_gits(project_id: str) -> NotDeclaredByGitError:
    return NotDeclaredByGitError(f"{fga_ids.project_object(project_id)} is not declared in git, and a role git declares belongs to a project git declares")


async def _declaring_gate(*, context: AuthzContext, database: Database, project_id: str) -> OpenFgaClient:
    """The OpenFGA client, for the identity that declares roles, in a project git declares.

    Raises:
        ProjectNotFoundError: The project is absent, or the caller may neither declare a role nor create one in it.
        PermissionDeniedError: The caller may create a role in the project and is not the declaring identity.
        NotDeclaredByGitError: Git does not declare the project.
    """
    if not await declares(context, verb=_DECLARES):
        await _project_gate(context=context, database=database, project_id=project_id, relation="can_create_role")
        raise PermissionDeniedError(f"{_DECLARES} on {context.settings.fga_root_object} is required to declare a role as git's")
    async with database.reading() as session:
        registered = await project_registry.get_project(session, project_id)
    if registered is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    # Refused before any tuple is written, and judged again on the project's locked row when the role is.
    if registered.managed_by != GIT:
        raise _project_is_not_gits(project_id)
    return decisions.require_fga(context.settings, context.client, feature="roles")


async def _standing_role(database: Database, project_id: str, role_id: uuid.UUID) -> RoleRecord | None:
    async with database.reading() as session:
        return await roles.read_role(session, project_id, role_id)


async def _role_gate(*, context: AuthzContext, database: Database, project_id: str, role_id: uuid.UUID, relation: str) -> tuple[OpenFgaClient, RoleRecord]:
    """The OpenFGA client and the role, for a caller holding `relation` on it; anybody else gets a missing role's 404.

    The declaring identity may also read a role git declares.
    """
    missing = RoleNotFoundError(f"role not found: {role_id}")
    refused: PermissionDeniedError | None = None
    try:
        await door_gates.require_relation(context, relation=relation, obj=roles.role_object(role_id))
    except PermissionDeniedError as exc:
        refused = exc
    role = await _standing_role(database, project_id, role_id)
    if refused is not None and not (role is not None and role.managed_by == GIT and await declares(context, verb=_DECLARES)):
        raise missing from refused
    if role is None:
        raise missing
    return decisions.require_fga(context.settings, context.client, feature="roles"), role


async def _changeable_role(
    *, context: AuthzContext, database: Database, project_id: str, role_id: uuid.UUID, relation: str, **recorded: str
) -> tuple[OpenFgaClient, RoleRecord]:
    """The OpenFGA client and the role, for a caller who may change it: only the declaring identity while git declares it.

    `recorded` are more fields of the audit record.

    Raises:
        RoleNotFoundError: The role is absent, or the caller may not change it.
        PermissionDeniedError: Git declares the role, and the caller holds `relation` but is not the declaring identity.
    """
    missing = RoleNotFoundError(f"role not found: {role_id}")
    role = await _standing_role(database, project_id, role_id)
    obj = roles.role_object(role_id)

    async def at_its_door() -> None:
        try:
            await door_gates.require_relation(context, relation=relation, obj=obj, **recorded)
        except PermissionDeniedError as exc:
            raise missing from exc

    if role is None:
        await at_its_door()
        raise missing
    await admit_change(context, manager=role.managed_by, obj=obj, verb=_DECLARES, at_its_door=at_its_door)
    return decisions.require_fga(context.settings, context.client, feature="roles"), role


async def _assignees(client: OpenFgaClient, role_id: uuid.UUID) -> list[str]:
    obj = roles.role_object(role_id)
    return sorted(t.user for t in await fga_reads.read_object_tuples(client, obj) if t.object == obj and t.relation == roles.ASSIGNEE)


@management_router.post(
    "/{project_id}/roles",
    status_code=status.HTTP_201_CREATED,
    responses={status.HTTP_200_OK: {"model": Role, "description": "A declared create of a role that stands: the role as it stands, with its assignees"}},
)
async def create_role(
    *,
    project_id: ProjectId,
    body: RoleCreateRequest,
    response: Response,
    context: AuthzContextDep,
    database: DatabaseDep,
    control: ControlEmitterDep,
) -> Role:
    """Create a role in a project, with nobody in it.

    Requires `can_create_role` on the project; adding people to the role needs `can_manage_assignees` on it. Refused with 404
    when the project does not exist or the caller may not create roles in it, 409 (code 2) when the project already has a
    role of the name, and 400 when the name is not valid.

    `managed_by: git` declares the role as managed from git. It requires `can_declare_roles` on the estate: without it
    a caller who may create roles in the project is refused with 403, and anyone else with 404. The project must be one
    that git declares, or it is refused with 409. When a declared role of the name exists, it is given the description
    sent and answered with 200. A role of the name that git does not declare is refused with 409 and left unchanged,
    unless `adopt` is sent: it is then declared with the people already in it, provided every role it holds is declared
    too. A 409 with code 14 means the role changed during the call: send it again.
    """
    require_new_name([body.name])
    claim = None if body.managed_by is None else Claim.ADOPT if body.adopt else Claim.DECLARE
    if claim is None:
        wired = await _project_gate(context=context, database=database, project_id=project_id, relation="can_create_role")
    else:
        wired = await _declaring_gate(context=context, database=database, project_id=project_id)
        if (stood := await _claimed(wired, context, database=database, project_id=project_id, body=body, claim=claim)) is not None:
            response.status_code = status.HTTP_200_OK
            return Role(**stood.model_dump(), assignees=await _assignees(wired, stood.id))
    return await _minted(wired, context, database=database, control=control, project_id=project_id, body=body)


async def _minted(
    wired: OpenFgaClient, context: AuthzContext, *, database: Database, control: CatalogControl, project_id: str, body: RoleCreateRequest
) -> Role:
    """Write the role's `project` tuple, then its row, so a role is listed only once its permissions work.

    The tuple is deleted again when the row is not written. One left by a request that stopped in between, or whose commit
    has an unknown outcome, names no role and grants nothing.

    Raises:
        ProjectNotFoundError: The project is gone, or it is being deleted.
        NamespaceAlreadyExistsError: The project already has a role of the name.
        NotDeclaredByGitError: The role is declared, and git no longer declares its project.
    """
    actor = caller_subject(context.token)
    role_id = uuid.uuid4()
    obj = roles.role_object(role_id)
    edge = fga_writes.ClientTuple(user=fga_ids.project_object(project_id), relation="project", object=obj)
    await fga_writes.write_tuples(wired, [edge], actor=actor, origin="create")  # noqa: TID251
    try:
        async with database.writing() as session:
            project = await project_registry.require_held(session, project_id)
            if body.managed_by is not None and project.managed_by != GIT:
                raise _project_is_not_gits(project_id)
            record = await roles.create_role(
                session, role_id=role_id, project=project_id, name=body.name, description=body.description, created_by=actor, managed_by=body.managed_by
            )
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


async def _claimed(
    wired: OpenFgaClient, context: AuthzContext, *, database: Database, project_id: str, body: RoleCreateRequest, claim: Claim
) -> RoleRecord | None:
    """The project's existing role of the name, marked as declared by git, or `None` when there is none.

    Raises:
        NotDeclaredByGitError: Git does not declare the role and it is not adopted, or it holds a role git does not declare,
            or git no longer declares the project. Nothing was changed.
        ConcurrentModificationError: The role was deleted, or its mark changed, since it was read.
    """
    async with database.reading() as session:
        stood = await roles.read_named(session, project_id, body.name)
    if stood is None:
        return None
    if stood.managed_by != GIT and claim is Claim.ADOPT and (held := await _undeclared_roles_in(wired, database, stood)):
        raise NotDeclaredByGitError(
            f"{roles.role_object(stood.id)} holds {', '.join(held)}, which git does not declare, so whoever fills them would decide who is in it; "
            "nothing was changed. Adopt them first, or take them out of it"
        )
    async with database.writing() as session:
        if not await project_registry.hold_declared(session, project_id):
            raise _project_is_not_gits(project_id)
        claimed = await roles.claim_role(session, stood=stood, claim=claim, description=body.description)
    if stood.managed_by != GIT:
        log.info("role_adopted", extra={"role": roles.role_object(claimed.id), "project": project_id, "by": caller_subject(context.token)})
    return claimed


def _role_ids(objects: list[str]) -> list[uuid.UUID]:
    """The uuid of each role object, leaving out ids that are no uuid."""
    found: list[uuid.UUID] = []
    for obj in objects:
        try:
            found.append(uuid.UUID(obj.removeprefix("role:")))
        except ValueError:
            continue
    return found


async def _undeclared_roles_in(wired: OpenFgaClient, database: Database, role: RoleRecord) -> list[str]:
    """The roles directly in `role` that git does not declare."""
    nested = _role_ids([user.partition("#")[0] for user in await _assignees(wired, role.id) if user.startswith("role:")])
    async with database.reading() as session:
        declared = {held.id for held in await roles.declared_roles(session, among=nested)}
    return sorted(roles.role_object(role_id) for role_id in nested if role_id not in declared)


async def _declared_roles_holding(wired: OpenFgaClient, database: Database, role: RoleRecord) -> list[str]:
    """The roles git declares that `role` is directly in."""
    naming = await subject_tuples.tuples_naming(wired, roles.assignees_of(role.id))
    holders = _role_ids([t.object for t in naming if t.relation == roles.ASSIGNEE and t.object.startswith("role:")])
    async with database.reading() as session:
        return sorted(roles.role_object(held.id) for held in await roles.declared_roles(session, among=holders))


@management_router.get("/{project_id}/roles")
async def list_roles(*, project_id: ProjectId, context: AuthzContextDep, database: DatabaseDep) -> RoleList:
    """List a project's roles by name, without who is in them.

    Requires `can_list_roles` on the project. Refused with 404 when the project does not exist or the caller may not list
    its roles.
    """
    await _project_gate(context=context, database=database, project_id=project_id, relation="can_list_roles")
    async with database.reading() as session:
        records = await roles.list_roles(session, project_id)
    return RoleList(roles=[Role(**record.model_dump()) for record in records])


@management_router.get("/{project_id}/roles/{role_id}")
async def get_role(*, project_id: ProjectId, role_id: uuid.UUID, context: AuthzContextDep, database: DatabaseDep) -> Role:
    """Return one role with the people and roles directly in it.

    Requires `can_read` on the role. Refused with 404 when the role does not exist or the caller may not read it.
    """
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
    """Delete a role and every grant made to it.

    Requires `can_delete` on the role, and `can_grant_admin` on each project the role makes people admins of. A role git
    declares is deleted only by the identity that applies the declaration, with 403 for others who could otherwise delete
    it. Refused with 404 when the role does not exist or the caller may not delete it, and with 409 (code 14), before
    anything is revoked, when a project would be left without an admin. A delete that fails part-way may have revoked some
    of the grants; the role is still listed, and deleting it again finishes the work.
    """
    wired, role = await _changeable_role(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_delete")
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
    """The OpenFGA user `raw` names: a principal, or another role of the project, declared by git where `role` is.

    Raises:
        InvalidInputError: It names neither, the role itself, or a role git does not declare for a declared one.
    """
    user = fga_ids.grantee_object(raw)
    if user.startswith("user:") and user != fga_ids.USER_WILDCARD:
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
    if role.managed_by == GIT and nested_role.managed_by != GIT:
        raise InvalidInputError(f"role {role.name!r} is declared in git and holds only roles git declares: {nested_role.name!r} is filled at its own doors")
    return user


def _admin_grant(*, context: AuthzContext, role: RoleRecord, **recorded: str) -> project_admins.Permit:
    """A check that the caller may make admins of the projects the role makes people admins of; refused as a missing role.

    Without it, whoever may fill a role could make admins through it. `recorded` are more fields of its audit records.
    """

    async def permit(projects: list[str]) -> None:
        root = context.settings.fga_root_object
        asked = [(_DECLARES_GRANTS, root)] if role.managed_by == GIT and projects else [("can_grant_admin", project) for project in projects]
        try:
            for relation, obj in asked:
                await door_gates.require_relation(context, relation=relation, obj=obj, **recorded)
        except PermissionDeniedError as exc:
            raise RoleNotFoundError(f"role not found: {role.id}") from exc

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
    """Add a person, or another role of the project, to a role.

    Requires `can_manage_assignees` on the role, and `can_grant_admin` on each project the role makes people admins of. Adding
    someone already in the role changes nothing. Name a role as `role:<id>#assignee`.

    Refused with 404 when the role does not exist or the caller may not fill it; with 403 when it would raise the caller's own
    access, or when git declares the role and the caller is not the identity that applies the declaration; with 400 when the
    assignee is neither a person nor another role of the project, when git declares this role but not that one, and when the
    roles would contain each other or be nested too deep; and with 409 (code 14) when the project's admins changed during the
    call: send it again.
    """
    grantee = grant_authority.recorded_grantee(body.user)
    wired, role = await _changeable_role(
        context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees", grantee=grantee
    )
    user = fga_ids.require_a_named_issuer(await _assignee(database=database, role=role, raw=body.user), context.settings.named_idp_ids)
    obj = roles.role_object(role.id)
    if context.token is not None:
        await grant_authority.refuse_self_elevation(wired, user=context.token.subject, grantee=user, relation=roles.ASSIGNEE, obj=obj)
    actor = caller_subject(context.token)
    tup = fga_writes.ClientTuple(user=user, relation=roles.ASSIGNEE, object=obj)
    told = announcing.grant_announcement(tup, action="grant_added", actor=actor_of(context.token))
    permit = _admin_grant(context=context, role=role, grantee=user)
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
    """Remove a person or a role from a role.

    Requires `can_manage_assignees` on the role, and `can_grant_admin` on each project the role makes people admins of.
    Removing someone who is not in the role changes nothing. Refused with 404 when the role does not exist or the caller may
    not change it, 403 when git declares the role and the caller is not the identity that applies the declaration, and 409
    (code 14) when a project would be left without an admin.
    """
    grantee = grant_authority.recorded_grantee(body.user)
    wired, role = await _changeable_role(
        context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees", grantee=grantee
    )
    user = fga_ids.grantee_object(body.user)
    obj = roles.role_object(role.id)
    actor = caller_subject(context.token)
    tup = fga_writes.ClientTuple(user=user, relation=roles.ASSIGNEE, object=obj)
    told = announcing.grant_announcement(tup, action="grant_revoked", actor=actor_of(context.token))
    permit = _admin_grant(context=context, role=role, grantee=user)
    async with announcer.announcing(door="role_unassign", target=obj, announcements=[told]) as filing:
        if await project_admins.withdraw(wired, [tup], actor=actor, origin="grant_api", permit=permit):
            audit(AuditAction.ROLE_UNASSIGN, AuditOutcome.SUCCESS, subject=actor, resource=obj, project=project_id, grantee=user)
            await filing.send(told)
    return Role(**role.model_dump(), assignees=await _assignees(wired, role.id))


@management_router.post("/{project_id}/roles/{role_id}/release")
async def release_role(*, project_id: ProjectId, role_id: uuid.UUID, context: AuthzContextDep, database: DatabaseDep) -> Role:
    """Stop managing a role from git, keeping the people in it and its grants.

    Requires the identity that applies git's declaration, which holds `can_declare_roles` on the estate. For a role git does
    not declare, a caller holding `can_manage_assignees` is answered the role unchanged. Refused with 404 when the role does
    not exist or the caller may not change it, 403 when git declares it and the caller is not that identity, and 409, naming
    them in `holds`, while the role is in roles git declares: take it out of them first.
    """
    wired, role = await _changeable_role(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees")
    if role.managed_by == GIT:
        if holders := await _declared_roles_holding(wired, database, role):
            raise ContainerHoldsError(
                f"role {role.name!r} is in roles git declares, which hold only roles git declares; take it out of them first", holds=holders
            )
        async with database.writing() as session:
            released = await roles.release_role(session, role.id)
        if released is None:
            raise RoleNotFoundError(f"role not found: {role_id}")
        log.info("role_released", extra={"role": roles.role_object(role.id), "project": project_id, "by": caller_subject(context.token)})
        role = released
    return Role(**role.model_dump(), assignees=await _assignees(wired, role.id))
