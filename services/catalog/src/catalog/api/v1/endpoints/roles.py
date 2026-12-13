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

A role the estate's declaration holds is git's (ADR 0235): the identity that reconciles the declaration
(``can_declare_roles`` on the estate root) makes it with ``managed_by: git``, takes one that stands only with ``adopt``,
and hands it back at its release door. While git declares a role, who is in it and its end are that identity's alone, and
every other caller its own door would admit is refused 403 (code 15); the identity fills, empties and ends no role git
does not declare, at these doors. So that nobody else decides who a declared role reaches or whether it stands, a
declared role belongs to a project git declares, whose delete is that identity's too and ends its roles with it, and
holds no role git does not declare: such an assignee is refused 400, an adopt of a role holding one is refused 409, and
a role or a project is released only once no declared role is held by it. The three rules above hold for the identity
as for anyone, with one difference: where a project's ``admin`` reaches the role it asks ``can_declare_grants`` on the
estate root, the verb it declares a project's administrators by, since it holds no rung on any project. The mark is
judged on the role as the request read it, so a change its door admitted just before an adopt lands, and is the
declaration's drift to correct.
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
from catalog.core.identifiers import require_names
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

#: The verb, on the estate root, of the identity that reconciles the roles git declares (ADR 0235), and the one it
#: declares a project's administrators by.
_DECLARES: Final = "can_declare_roles"
_DECLARES_GRANTS: Final = "can_declare_grants"


async def _project_gate(*, context: AuthzContext, database: Database, project_id: str, relation: str) -> OpenFgaClient:
    """The client, once the caller holds ``relation`` on an existing ``project_id``; else the missing project's 404."""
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
    """The client, once the caller is the identity that declares roles and git declares ``project_id``. A caller who is
    not is answered as the role door answers a create of theirs, and one it would admit is told what declaring asks.

    Raises:
        ProjectNotFoundError: The project is absent, or its caller may neither declare a role nor create one in it.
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
    # Answered here before any tuple is written; the role's own write judges it again on the project's locked row.
    if registered.managed_by != GIT:
        raise _project_is_not_gits(project_id)
    return decisions.require_fga(context.settings, context.client, feature="roles")


async def _standing_role(database: Database, project_id: str, role_id: uuid.UUID) -> RoleRecord | None:
    async with database.reading() as session:
        return await roles.read_role(session, project_id, role_id)


async def _role_gate(*, context: AuthzContext, database: Database, project_id: str, role_id: uuid.UUID, relation: str) -> tuple[OpenFgaClient, RoleRecord]:
    """The client and the role, once the caller holds ``relation`` on standing role ``role_id`` of ``project_id``, or is
    the declaring identity reading a role git declares, to find where it drifted; else the missing role's 404."""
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
    *, context: AuthzContext, database: Database, project_id: str, role_id: uuid.UUID, relation: str
) -> tuple[OpenFgaClient, RoleRecord]:
    """The client and standing role ``role_id`` of ``project_id``, for a caller who may change it: the holder of
    ``relation`` on it while its project's doors manage it, and the declaring identity while git declares it
    (``declared.admit_change``).

    Raises:
        RoleNotFoundError: The role is absent, or its caller may not change it.
        PermissionDeniedError: Git declares the role, and its caller holds ``relation`` without being the declaring
            identity.
    """
    missing = RoleNotFoundError(f"role not found: {role_id}")
    role = await _standing_role(database, project_id, role_id)
    obj = roles.role_object(role_id)

    async def at_its_door() -> None:
        try:
            await door_gates.require_relation(context, relation=relation, obj=obj)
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
async def create_role(  # noqa: PLR0913 — the project, the role, the answer's status and the request's wiring
    *,
    project_id: ProjectId,
    body: RoleCreateRequest,
    response: Response,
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

    A create with ``managed_by: git`` is the declaring identity's (``can_declare_roles`` on the estate root, ADR 0235)
    and makes the role as git's. Where a role of the name stands, it is answered 200 as it stands, given the
    description the create names: one git declares already, and one it does not only when the create says ``adopt``,
    which marks it with whoever is in it; without ``adopt`` such a role is refused 409 (code 2) and left as it stood.
    A role that ended or changed hands while the create claimed it is answered 409 (code 14), to be sent again.
    \f

    Raises:
        InvalidInputError: The name is not a name (ADR 0173 §4).
        ProjectNotFoundError: The project is absent, or its caller may not create a role in it.
        PermissionDeniedError: The create declares the role as git's, and its caller is not the declaring identity.
        NamespaceAlreadyExistsError: A standing role of the project holds the name.
        NotDeclaredByGitError: The create declares the role, and git does not declare its project; or one git does not
            declare holds the name, and the create does not adopt it or the role holds a role git does not declare.
        ConcurrentModificationError: The standing role ended, or its mark changed, while the create claimed it.
    """
    require_names([body.name])
    claim = None if body.managed_by is None else Claim.ADOPT if body.adopt else Claim.DECLARE
    if claim is None:
        wired = await _project_gate(context=context, database=database, project_id=project_id, relation="can_create_role")
    else:
        wired = await _declaring_gate(context=context, database=database, project_id=project_id)
        if (stood := await _claimed(wired, context, database=database, project_id=project_id, body=body, claim=claim)) is not None:
            response.status_code = status.HTTP_200_OK
            return Role(**stood.model_dump(), assignees=await _assignees(wired, stood.id))
    return await _minted(wired, context, database=database, control=control, project_id=project_id, body=body)


async def _minted(  # noqa: PLR0913 — the store, the caller, the database, the emitter and the role to make
    wired: OpenFgaClient, context: AuthzContext, *, database: Database, control: CatalogControl, project_id: str, body: RoleCreateRequest
) -> Role:
    """The role ``body`` names, made in ``project_id``: its ``project`` edge, then its row with its announcement, the
    edge removed again where the row is not written.

    Raises:
        NamespaceAlreadyExistsError: A standing role of the project holds the name.
        NotDeclaredByGitError: The create declares the role, and git no longer declares its project.
    """
    actor = caller_subject(context.token)
    role_id = uuid.uuid4()
    obj = roles.role_object(role_id)
    edge = fga_writes.ClientTuple(user=fga_ids.project_object(project_id), relation="project", object=obj)
    await fga_writes.write_tuples(wired, [edge], actor=actor, origin="create")  # noqa: TID251
    try:
        async with database.writing() as session:
            if body.managed_by is not None and not await project_registry.hold_declared(session, project_id):
                raise _project_is_not_gits(project_id)
            record = await roles.create_role(
                session, role_id=role_id, project=project_id, name=body.name, description=body.description, created_by=actor, managed_by=body.managed_by
            )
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


async def _claimed(  # noqa: PLR0913 — the store, the caller, the database and the declared create
    wired: OpenFgaClient, context: AuthzContext, *, database: Database, project_id: str, body: RoleCreateRequest, claim: Claim
) -> RoleRecord | None:
    """The standing role of ``project_id`` the declared create ``body`` names, claimed for git; ``None`` when no role of
    the project holds the name, so the create makes one. A role this marks is logged, as its release is.

    Raises:
        NotDeclaredByGitError: Git does not declare the role and the create does not adopt it, or the role holds a role
            git does not declare, or git no longer declares the project; nothing was changed.
        ConcurrentModificationError: The role ended, or its mark changed, between its read and its claim.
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
    """The uuid of each ``role:<uuid>`` among ``objects``; an id no role door minted names no role."""
    found: list[uuid.UUID] = []
    for obj in objects:
        try:
            found.append(uuid.UUID(obj.removeprefix("role:")))
        except ValueError:
            continue
    return found


async def _undeclared_roles_in(wired: OpenFgaClient, database: Database, role: RoleRecord) -> list[str]:
    """The roles directly in ``role`` that git does not declare, as OpenFGA objects, sorted."""
    nested = _role_ids([user.partition("#")[0] for user in await _assignees(wired, role.id) if user.startswith("role:")])
    async with database.reading() as session:
        declared = {held.id for held in await roles.declared_roles(session, among=nested)}
    return sorted(roles.role_object(role_id) for role_id in nested if role_id not in declared)


async def _declared_roles_holding(wired: OpenFgaClient, database: Database, role: RoleRecord) -> list[str]:
    """The roles git declares that ``role`` is directly in, as OpenFGA objects, sorted."""
    naming = await subject_tuples.tuples_naming(wired, roles.assignees_of(role.id))
    holders = _role_ids([t.object for t in naming if t.relation == roles.ASSIGNEE and t.object.startswith("role:")])
    async with database.reading() as session:
        return sorted(roles.role_object(held.id) for held in await roles.declared_roles(session, among=holders))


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
    reaches the role: every tuple naming it and on it, and its row (:func:`role_grants.end_role`). A role git declares
    is ended by the declaring identity alone.

    Refused 409 (code 14) while ending it would leave a project whose ``admin`` reaches nobody, before anything is revoked. An
    ending that fails part-way leaves the role listed and deletable, so calling the door again finishes it, and what it
    took is announced though the ending failed after it ([[LH-576]]).
    \f

    Raises:
        RoleNotFoundError: The role is absent, or its caller may not delete it.
        PermissionDeniedError: Git declares the role, and its caller could delete it were it not.
        ConcurrentModificationError: Ending it would strand a project.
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
    """The OpenFGA user ``raw`` names as an assignee of ``role``: a principal, or another standing role of its project,
    which git declares where it declares ``role``, so nobody else decides who a declared role reaches."""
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
    if role.managed_by == GIT and nested_role.managed_by != GIT:
        raise InvalidInputError(f"role {role.name!r} is declared in git and holds only roles git declares: {nested_role.name!r} is filled at its own doors")
    return user


def _admin_grant(*, context: AuthzContext, role: RoleRecord) -> project_admins.Permit:
    """Asks, of each project whose ``admin`` reaches ``role``, what making its administrator asks of the caller admitted
    to change the role: ``can_grant_admin`` on that project, and of the declaring identity, admitted because git
    declares the role, ``can_declare_grants`` on the estate root. A refusal answers the missing role's 404, as the
    role's own gate does."""

    async def permit(projects: list[str]) -> None:
        root = context.settings.fga_root_object
        asked = [(_DECLARES_GRANTS, root)] if role.managed_by == GIT and projects else [("can_grant_admin", project) for project in projects]
        try:
            for relation, obj in asked:
                await door_gates.require_relation(context, relation=relation, obj=obj)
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
    """Assign one principal or standing role of the project to the role, gated on its ``can_manage_assignees``, and on
    the project's ``can_grant_admin`` while the project's ``admin`` reaches the role. Idempotent. Who is in a role git
    declares is the declaring identity's alone to change.

    The assignment is one Write with the project's ``admin_revision`` (:func:`project_admins.confer`), judged on the
    read that found whether ``admin`` reaches the role.
    \f

    Raises:
        RoleNotFoundError: The role is absent, or its caller may not manage its assignees.
        PermissionDeniedError: Git declares the role and its caller is not the declaring identity, or the assignment would
            raise the caller's own access.
        InvalidInputError: The assignee is the role itself, neither a principal nor a role, no standing role of the project,
            or a role git does not declare where it declares this one.
        ConcurrentModificationError: Who administers the project changed under both of the assignment's reads.
    """
    wired, role = await _changeable_role(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees")
    user = fga_ids.require_a_named_issuer(await _assignee(database=database, role=role, raw=body.user), context.settings.named_idp_ids)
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
        RoleNotFoundError: The role is absent, or its caller may not manage its assignees.
        PermissionDeniedError: Git declares the role, and its caller is not the declaring identity.
        ConcurrentModificationError: The removal would leave the project nobody administers.
    """
    wired, role = await _changeable_role(context=context, database=database, project_id=project_id, role_id=role_id, relation="can_manage_assignees")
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


@management_router.post("/{project_id}/roles/{role_id}/release")
async def release_role(*, project_id: ProjectId, role_id: uuid.UUID, context: AuthzContextDep, database: DatabaseDep) -> Role:
    """Hand a role git declares back to its project's role doors (ADR 0235): its mark is cleared, and it keeps its
    assignees and every grant made to it.

    The declaring identity calls it when the declaration stops naming the role and keeps it; the catalog's converge
    releases every declared role once git names no declaring identity.
    A role its own doors already manage is answered as it stands, to whoever may fill it.
    \f

    Raises:
        RoleNotFoundError: The role is absent, its caller may not change it, or it ended before the write.
        PermissionDeniedError: Git declares the role, and its caller is not the declaring identity.
        ContainerHoldsError: A role git declares holds the role.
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
