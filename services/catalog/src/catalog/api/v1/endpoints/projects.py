"""The endpoints that create, list, protect, release and delete projects, the lakehouse's tenants.

The router-wide guard only authenticates these paths, so each handler makes its own permission check. A caller who may
not see a project is answered the same 404 as for a missing one, so that nobody can find out which projects exist.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Annotated, Final, Protocol

from fastapi import APIRouter, Depends
from lance_namespace import (
    ConcurrentModificationError,
    InvalidInputError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, Field, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api import announcing
from catalog.api import idempotency as idem
from catalog.api.announcing import Announcer, AnnouncerDep
from catalog.api.authz import decisions, door_gates, hierarchy, object_grants, visible_pages
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.declared import DECLARES_PROJECTS, Author, admit_change, admit_read, author_of, refuse_what_git_declares
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.api.security import CurrentToken, actor_of, record_actor_of
from catalog.core.config import CatalogStore, Settings
from catalog.core.not_found import ProjectNotFoundError
from catalog.schemas import (
    CreateProjectRequest,
    DeleteProjectResponse,
    ProjectListing,
    ProjectResponse,
    ProjectWarehouse,
    ProtectionResponse,
    SetProtectionRequest,
)
from catalog.services import declaration, delete_runs, granted_creates, role_grants, roles, warehouses
from catalog.services import maintenance_policies as kept_policies
from catalog.services import projects as project_registry
from catalog.services.announcement_intents import Announcement, ControlMessage, ProjectGone, ProjectStands
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_control import CatalogControl, owe_control
from catalog.services.registries import GIT, Claim, ListingKey, ProtectionChange, judge_claim
from catalog.services.row_holds import DeleteRun
from catalog.services.row_locks import waiting_at_most
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_reads, fga_resilience, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.settings import FgaSettings
from lakehouse.naming import ANONYMOUS, CONTROL_ID_RE
from lakehouse.records.project_records import ProjectRecord
from lakehouse.records.warehouse_records import WarehouseRecord
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/projects", tags=["projects"])

#: What this listing's page tokens are sealed for.
_LISTING: Final = "projects"

_ID_RE = CONTROL_ID_RE


#: How long one project's admins may take to look up, in a single attempt, since retries alone could outlast the request.
_ADMINS_TIMEOUT_SECONDS = 2.0


async def _admins_for(client: OpenFgaClient | None, settings: FgaSettings, project: str) -> list[str] | None:
    """Everyone who may administer the project, through roles included; `None` when OpenFGA gave no whole answer in time.

    With authorization off the list is empty.
    """
    if (client := decisions.wired(settings, client)) is None:
        return []
    try:
        async with asyncio.timeout(_ADMINS_TIMEOUT_SECONDS):
            listing = await fga_reads.list_users(
                client,
                relation="can_administer",
                obj=fga_ids.project_object(project),
                deadline_seconds=settings.fga_list_deadline_seconds,
                retry=fga_resilience.ONE_ATTEMPT,
            )
    except ServiceUnavailableError, TimeoutError:
        log.warning("project_admins_unavailable", extra={"project": project})
        return None
    return None if listing.truncated else listing.users


class Tenant(BaseModel):
    """A project's row and the warehouses that stand in it."""

    model_config = ConfigDict(frozen=True)

    record: ProjectRecord
    warehouses: list[ProjectWarehouse] = Field(default_factory=list)

    def response(self, admins: list[str] | None) -> ProjectResponse:
        """The project as the endpoints answer it; `admins` is `None` when OpenFGA did not answer."""
        record = self.record
        return ProjectResponse(
            project=record.id,
            warehouses=self.warehouses,
            admins=admins or [],
            admins_unanswered=admins is None,
            protected=record.protected,
            protected_by=record.protected_by,
            managed_by=GIT if record.managed_by == GIT else "self",
        )


async def _tenants(database: Database, records: list[ProjectRecord]) -> list[Tenant]:
    """Each project with its warehouses, read in one query."""
    async with database.reading() as session:
        held = await warehouses.warehouses_of(session, [record.id for record in records])
    return [Tenant(record=record, warehouses=[_held(w) for w in held.get(record.id, [])]) for record in records]


def _held(record: WarehouseRecord) -> ProjectWarehouse:
    return ProjectWarehouse(id=record.id, bucket=record.bucket, status=record.status)


@management_router.post("", response_model_exclude_none=True)
async def create_project(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    body: CreateProjectRequest,
) -> ProjectResponse:
    """Create a project and make its creator an admin of it.

    Requires `can_create_project` on the estate. A person becomes the project's admin and may not send `admin`; a machine
    must name a person in `admin`. Creating a project that already exists changes nothing but grants the admin again, so
    a retry is safe. Refused with 403 when git declares the existing project, and with 409 while it is being deleted.

    With `managed_by: git` the project is one that git declares: the call requires `can_declare_projects` instead and
    grants no admin. If the project exists and git does not declare it, the call is refused with 409 and changes nothing,
    unless `adopt` is set.
    """
    project_id = body.id
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    claim = None if body.managed_by is None else Claim.ADOPT if body.adopt else Claim.DECLARE
    admin = object_grants.project_admin_for(context.token, body.admin) if claim is None else None
    verb = "can_create_project" if claim is None else DECLARES_PROJECTS
    await door_gates.require_relation(context, relation=verb, obj=context.settings.fga_root_object)
    # After the permission check, so a refused caller does not learn which issuers the deployment names.
    if body.admin is not None and admin is not None:
        fga_ids.require_a_named_issuer(fga_ids.user_object(admin), context.settings.named_idp_ids)
    # Before the create files its announcements, so that a refused create announces nothing.
    if (stands := await hierarchy.standing_project(database, project_id)) is not None:
        if claim is None:
            refuse_what_git_declares(stands.managed_by, obj=fga_ids.project_object(project_id), token=context.token)
        judge_claim(stands.managed_by, claim, obj=fga_ids.project_object(project_id))
    record = await establish_project(
        context.settings, context.client, announcer, database=database, project_id=project_id, admin=admin, author=author_of(context.token), claim=claim
    )
    return Tenant(record=record).response(await _admins_for(context.client, context.settings, project_id))


async def establish_project(
    settings: Settings,
    client: OpenFgaClient | None,
    announcer: Announcer,
    *,
    database: Database,
    project_id: str,
    admin: str | None,
    author: Author | None,
    claim: Claim | None = None,
) -> ProjectRecord:
    """Create the project with its admin's grant, or grant the admin again on one that exists.

    Does not check the caller's permission. It may be called again: an existing project keeps its creator, its creation
    time and its deletion protection. The grant is written before the row commits, and taken back from a new project whose
    commit fails (ADR 0230). The announcements are filed before the row, so a create that stops later is still announced.

    Args:
        settings: The catalog's settings.
        client: The OpenFGA client.
        announcer: Where the announcements are filed and sent.
        database: The catalog's database.
        project_id: The project to create.
        admin: The person to make its admin; `None` grants nobody.
        author: Who the audit trail and the events name.
        claim: Set when git declares the project: whether one that exists may be taken over.

    Raises:
        ConcurrentModificationError: The project is being deleted.
        NotDeclaredByGitError: The project exists, git does not declare it, and `claim` does not take it over.
    """
    # The audit trail and the grants name the subject; the events name the actor.
    writer, announced = (author.subject, author.actor) if author is not None else (None, None)
    obj = fga_ids.project_object(project_id)
    created = Announcement(
        evidence=ProjectStands(project=project_id),
        message=ControlMessage(event=CatalogControlEvent(action="project_created", object_type="project", object_id=obj, actor=announced)),
    )
    # Must match when `seed_project_admin` writes the grant.
    seeds = author is not None and admin is not None and decisions.wired(settings, client) is not None
    admin_granted = (
        announcing.grant_announcement(
            fga_writes.ClientTuple(user=fga_ids.user_object(admin), relation="admin", object=obj),
            action="grant_added",
            actor=announced,
            extra={"reason": "project_created"},
        )
        if seeds
        else None
    )
    filed = announcer.announcing(door="create_project", target=obj, announcements=[created, *([admin_granted] if admin_granted is not None else [])])
    async with filed as filing:

        async def owe(session: AsyncSession, *, new: bool, granted: bool) -> list[OwedEvent | None]:
            # An existing project was announced when it was made, so only its grant can be news.
            told = [*([created] if new else []), *([admin_granted] if granted and admin_granted is not None else [])]
            return [await filing.owe(session, announcement) for announcement in told]

        made = _Made(project_id=project_id, admin=admin, writer=writer, claim=claim)
        record, new, granted, owed = await _write_project(settings, client, database=database, made=made, owe=owe)
        log.info("project_created", extra={"project": project_id, "existing": not new})
        await filing.sent(*owed)
        if new:
            audit(AuditAction.PROJECT_CREATE, AuditOutcome.SUCCESS, subject=writer, resource=obj, reason="declared" if claim is not None else "door")
        if granted and admin is not None and admin_granted is not None:
            audit(
                AuditAction.ACCESS_GRANT,
                AuditOutcome.SUCCESS,
                subject=writer,
                resource=obj,
                grantee=fga_ids.user_object(admin),
                relation="admin",
                reason="project_created",
            )
    return record


class _Made(BaseModel):
    """What a create was asked to make."""

    model_config = ConfigDict(frozen=True)

    project_id: str
    admin: str | None
    writer: str | None
    claim: Claim | None


class _OwesACreate(Protocol):
    """Owes the events of a create in its transaction."""

    def __call__(self, session: AsyncSession, *, new: bool, granted: bool) -> Awaitable[list[OwedEvent | None]]: ...


async def _write_project(
    settings: Settings,
    client: OpenFgaClient | None,
    *,
    database: Database,
    made: _Made,
    owe: _OwesACreate,
) -> tuple[ProjectRecord, bool, bool, list[OwedEvent | None]]:
    """Write the project's row, its admin's grant and the events that announce them.

    Returns:
        The project, whether it is new, whether the grant was written, and the events to send.
    """
    project_id, writer = made.project_id, made.writer
    obj = fga_ids.project_object(project_id)

    made_new = False

    async def write(session: AsyncSession) -> tuple[ProjectRecord, bool]:
        nonlocal made_new
        record, made_new = await project_registry.establish(session, project_id, created_by=writer, claim=made.claim)
        return record, made_new

    async def grant(_record: ProjectRecord) -> bool:
        return await object_grants.seed_project_admin(client, settings, writer, project=project_id, admin=made.admin)

    async def stands(session: AsyncSession) -> bool:
        return await project_registry.get_project_record(session, project_id) is not None

    async def take_back() -> None:
        await object_grants.take_back_created(settings, client, obj=obj, actor=writer or ANONYMOUS)

    async def owing(session: AsyncSession, _record: ProjectRecord, *, granted: bool) -> list[OwedEvent | None]:
        return await owe(session, new=made_new, granted=granted)

    return await granted_creates.create_with_grants(database, key=obj, write=write, grant=grant, stands=stands, take_back=take_back, owe=owing)


async def _sees_every_project(context: AuthzContext) -> bool:
    """Whether the caller may list every project: the estate admin, or anyone while authorization is off. Audited when it may.

    Any other caller is answered a shorter list, and not refused.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer.
    """
    if (authz := decisions.authorization(context)) is None:
        return True
    root = context.settings.fga_root_object
    try:
        observer = await fga_reads.check(authz.client, user=authz.subject, relation="can_list_all_projects", obj=root)
    except ServiceUnavailableError:
        audit(AuditAction.LIST_PROJECTS, AuditOutcome.FAILURE, subject=authz.subject, resource=root, reason="authz_unavailable")
        raise
    if observer:
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_list_all_projects", subject=authz.subject, resource=root, reason="list_projects")
    return observer


@management_router.get("")
async def list_projects(
    *, context: AuthzContextDep, database: DatabaseDep, tokens: ListingTokensDep, limit: ListLimit, page_token: str | None = None
) -> ProjectListing:
    """List the projects the caller is a member or an admin of, oldest first, a page at a time.

    A caller with `can_list_all_projects` on the estate gets every project. `admins` names everyone who may administer
    the project, through roles included. It is empty with `admins_unanswered: true` when that could not be looked up, and
    empty when authorization is off.

    A page may be short, or empty, while more projects follow: read on while the answer has a `page_token`.
    """
    authz = None if await _sees_every_project(context) else decisions.authorization(context)
    seen = await visible_pages.seen_by(authz, context, "project", relation="member")
    among = None if seen is None else {obj.partition(":")[2] for obj in seen}

    async def fetch(after: ListingKey | None, size: int) -> list[tuple[ListingKey, ProjectRecord]]:
        async with database.reading() as session:
            found = await project_registry.project_page(session, after=after, limit=size, among=among)
        return [(project_registry.listing_key(record), record) for record in found]

    async def judged_on(records: Sequence[ProjectRecord]) -> list[str | None]:
        return [fga_ids.project_object(record.id) for record in records]

    page, last = await visible_pages.judged_rows(
        authz,
        relation="member",
        fetch=fetch,
        objects_of=judged_on,
        after=tokens.read(_LISTING, page_token, ListingKey),
        limit=limit,
    )
    tenants = await _tenants(database, page)
    # All at once, so that a slow OpenFGA costs the request one lookup's timeout and not one for each project.
    admins = await asyncio.gather(*(_admins_for(context.client, context.settings, tenant.record.id) for tenant in tenants))
    return ProjectListing(projects=[tenant.response(held) for tenant, held in zip(tenants, admins, strict=True)], page_token=tokens.seal(_LISTING, last))


async def readable_project(project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The project, for a caller who may see it.

    That is a member or an admin of it, a caller with `can_list_all_projects` on the estate or, while git declares it, one
    with `can_declare_projects`.

    Raises:
        InvalidInputError: The id is malformed.
        ProjectNotFoundError: The project is missing, or the caller may not see it.
    """
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    obj = fga_ids.project_object(project_id)
    doors = [decisions.Right(relation="can_list_all_projects", obj=context.settings.fga_root_object), decisions.Right(relation="member", obj=obj)]
    standing = partial(hierarchy.standing_project, database, project_id)
    try:
        await admit_read(context, obj=obj, doors=doors, verb=DECLARES_PROJECTS, standing=standing)
    except PermissionDeniedError as exc:
        raise ProjectNotFoundError(f"project not found: {project_id}") from exc
    if (record := await standing()) is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    return record


@management_router.get("/{project_id}")
async def get_project(*, record: Annotated[ProjectRecord, Depends(readable_project)], context: AuthzContextDep, database: DatabaseDep) -> ProjectResponse:
    """Describe one project, with its warehouses and its admins.

    Answered to a member or an admin of the project and to a caller with `can_list_all_projects` on the estate. A project
    git declares is also answered to a caller with `can_declare_projects`. Anyone else gets 404, as for a project that
    does not exist.
    """
    (tenant,) = await _tenants(database, [record])
    return tenant.response(await _admins_for(context.client, context.settings, record.id))


async def administered_project(project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The project, for a caller who may change it.

    That is a caller with `can_administer` on it or, while git declares it, only the identity that applies the
    declaration (ADR 0235).

    Raises:
        InvalidInputError: The id is malformed.
        ProjectNotFoundError: The project is missing, or the caller does not administer it. One answer for both, so that
            nobody can find out which projects exist.
        PermissionDeniedError: The caller administers the project, but git declares it.
    """
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    if (record := await hierarchy.standing_project(database, project_id)) is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    obj = fga_ids.project_object(project_id)

    async def administers() -> None:
        try:
            await door_gates.require_relation(context, relation="can_administer", obj=obj)
        except PermissionDeniedError as exc:
            raise ProjectNotFoundError(f"project not found: {project_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=obj, verb=DECLARES_PROJECTS, at_its_door=administers)
    return record


async def project_to_delete(project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The project, for a caller who may start or finish its delete.

    A caller with `can_administer` starts one. The delete revokes that caller's own grant, so the project's row names who
    started it, and that caller may finish it. So may a caller with `can_finish_project_delete` on the estate, in case
    the one who started it is gone.

    Raises:
        InvalidInputError: The id is malformed.
        ProjectNotFoundError: The project is missing, or the caller may not delete it.
        PermissionDeniedError: The caller could delete the project, but git declares it.
    """
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    async with database.reading() as session:
        record = await project_registry.get_project_record(session, project_id)
    if record is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    obj = fga_ids.project_object(project_id)
    starter = record.deleting_by
    if starter is not None and starter == caller_subject(context.token):
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=project_registry.DELETING_BY, subject=starter, resource=obj)
        return record

    async def may_delete() -> None:
        doors = [decisions.Right(relation="can_administer", obj=obj)]
        if starter is not None:
            doors.append(decisions.Right(relation="can_finish_project_delete", obj=context.settings.fga_root_object))
        try:
            await door_gates.require_any_relation(context, doors=doors, about=obj)
        except PermissionDeniedError as exc:
            raise ProjectNotFoundError(f"project not found: {project_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=obj, verb=DECLARES_PROJECTS, at_its_door=may_delete)
    return record


@management_router.post("/{project_id}/release", response_model_exclude_none=True)
async def release_project(record: Annotated[ProjectRecord, Depends(administered_project)], context: AuthzContextDep, database: DatabaseDep) -> ProjectResponse:
    """Stop a project from being declared in git, so that its own admins manage it again.

    The project keeps its warehouses, data, grants and deletion protection. A later declaration does not take back the
    grants that git had made on it. A project git does not declare is answered unchanged.

    Requires `can_declare_projects` on the estate while git declares the project, and `can_administer` on the project
    otherwise. An admin of a project git declares is refused with 403, and anyone else gets 404. Refused with 409 while
    the project holds a role git declares.
    """
    if record.managed_by is not None:
        async with database.writing() as session:
            released = await project_registry.set_manager(session, record.id, manager=None)
            # After the row's write, which waits for any declared role still being made in the project.
            if held := await roles.declared_roles(session, project=record.id):
                raise hierarchy.ContainerHoldsError(
                    f"project {record.id!r} holds roles git declares, which belong to a project git declares; release or end them first",
                    holds=[roles.role_object(role.id) for role in held],
                )
            await declaration.forget_grants_on(session, fga_ids.project_object(record.id))
        if released is None:
            raise ProjectNotFoundError(f"project not found: {record.id}")
        log.info("project_released", extra={"project": record.id, "by": caller_subject(context.token)})
        record = released
    (tenant,) = await _tenants(database, [record])
    return tenant.response(await _admins_for(context.client, context.settings, record.id))


@management_router.post("/{project_id}/protection", response_model_exclude_none=True)
async def set_project_protection(
    *,
    record: Annotated[ProjectRecord, Depends(administered_project)],
    body: SetProtectionRequest,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> ProtectionResponse:
    """Turn the project's deletion protection on or off. A protected project is deleted only with `force=true`.

    Requires `can_administer` on the project; anyone else gets 404. While git declares the project, only a caller with
    `can_declare_projects` on the estate may change it, and its admins are refused with 403.

    A change is announced as a `project_protected` or `project_unprotected` event, and a call that changes nothing is not.
    Protecting a protected project keeps who protected it first.
    """
    actor = actor_of(token)
    change = ProtectionChange(protected=body.protected, by=record_actor_of(token))
    await protect_project(database, control, record.id, change=change, actor=actor, judged=record)
    return ProtectionResponse(id=record.id, protected=body.protected)


async def protect_project(
    database: Database, control: CatalogControl, project_id: str, *, change: ProtectionChange, actor: str | None, judged: ProjectRecord | None = None
) -> None:
    """Set the project's deletion protection and announce a change of it. Does not check the caller's permission.

    Raises:
        ProjectNotFoundError: The project's row is gone.
    """
    async with database.writing() as session:
        written = await project_registry.set_protection(session, project_id, change=change, judged=judged)
        if written is None:
            raise ProjectNotFoundError(f"project not found: {project_id}")
        before, after = written
        if before.protected == after.protected:
            return
        owed = await owe_control(
            control,
            session,
            action="project_protected" if change.protected else "project_unprotected",
            object_type="project",
            object_id=fga_ids.project_object(project_id),
            actor=actor,
        )
    log.info("project_protection_set", extra={"project": project_id, "protected": change.protected})
    await control.send(owed)


async def _start_delete(record: ProjectRecord, database: Database, *, token: CurrentToken, force: bool) -> DeleteRun:
    """Check that the project may be deleted, and record this attempt on its row.

    The row is written before the warehouses are read: the write waits for every warehouse create and every grant that
    holds the project, so what those commit is seen here. From then on none can start. A refusal leaves the row as it was.

    The refusals tell of the project's protection and warehouses, so call this only for a caller who may delete it.

    Raises:
        ProtectedContainerError: The project is protected and `force` is false.
        ContainerHoldsError: Warehouses name the project, those deleted with their bucket's bytes kept included.
        ProjectNotFoundError: The project was deleted meanwhile.
        ConcurrentModificationError: The project changed since it was read, or another delete of it runs.
    """
    project_id = record.id
    hierarchy.require_not_protected(protected=record.protected, kind="project", obj_id=project_id, force=force)
    attempt = delete_runs.new_attempt()
    async with database.writing() as session, waiting_at_most(session, what=f"project {project_id!r}"):
        # Before anything is destroyed, so that a retry finds the delete and who started it whichever step fails.
        if await project_registry.mark_deleting(session, record, by=caller_subject(token), attempt=attempt) is None:
            if await project_registry.get_project_record(session, project_id) is None:
                raise ProjectNotFoundError(f"project not found: {project_id}")
            raise ConcurrentModificationError(f"project {project_id!r} changed while it was deleted, or another delete of it runs; retry")
        held = await warehouses.named_by(session, project_id)
        if held:
            raise _holds(project_id, held)
    return DeleteRun(kind="project", object_id=project_id, attempt=attempt, database=database)


def _holds(project_id: str, held: list[WarehouseRecord]) -> hierarchy.ContainerHoldsError:
    """The refusal that names each warehouse in the way and the call that removes it."""
    standing = [w.id for w in held if w.deleted_at is None]
    kept = [w.id for w in held if w.deleted_at is not None and not w.is_claim]
    claimed = [w.id for w in held if w.is_claim]
    parts = []
    if claimed:
        parts.append(
            f"is creating {len(claimed)} warehouse(s): {', '.join(claimed)}. Let each create finish; a create that stopped "
            "leaves a claim the catalog withdraws once a request's lease has passed"
        )
    if standing:
        parts.append(
            f"still holds {len(standing)} warehouse(s): {', '.join(standing)}. Delete each one first — "
            "DELETE /management/v1/warehouses/{id} (its own bucket purge is a separate opt-in)"
        )
    if kept:
        parts.append(
            f"still holds the bytes of {len(kept)} deleted warehouse(s) in their buckets: {', '.join(kept)}. Purge each — "
            "DELETE /management/v1/warehouses/{id}?purge_bucket=true"
        )
    return hierarchy.ContainerHoldsError(
        f"project '{project_id}' {'; and '.join(parts)} — then delete the project. There is deliberately no cascade here: "
        "retiring a tenant must never be able to destroy its buckets transitively in one request.",
        holds=[w.id for w in held],
    )


@management_router.delete("/{project_id}")
async def delete_project(
    *,
    project_id: str,
    keyed: idem.KeyedDoorDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    force: bool = False,
) -> DeleteProjectResponse:
    """Delete an empty project, with its grants, its roles, its label definitions and its maintenance policy.

    Requires `can_administer` on the project; anyone else gets 404. While git declares the project, only a caller with
    `can_declare_projects` on the estate may delete it, without `force`, and its admins are refused with 403.

    Refused with 409 while the project is protected, unless `force=true` (`protected` in the answer is its id), and while
    it still has warehouses, which `holds` names. A deleted warehouse whose bucket still holds its data counts too.
    Delete each with `DELETE /management/v1/warehouses/{id}` first; there is no option that deletes them together with the
    project.

    If the delete fails part-way, send it again to finish it. Until then the project answers 404 everywhere else, and only
    the caller who started the delete, a remaining admin or a caller with `can_finish_project_delete` on the estate can
    finish it. A second delete while one runs is refused with 409; retry it later. A repeat with the same
    `Idempotency-Key` is answered as the first was and deletes nothing.
    """
    # Before the project is read, so that a repeated delete never removes a project created since under the same id.
    converge = await keyed.begin(target=fga_ids.project_object(project_id), takeover="unknown")
    if converge.replay is not None:
        return DeleteProjectResponse.model_validate(converge.replay.body)
    record = await project_to_delete(project_id, context, database)
    if record.managed_by == GIT and force:
        raise InvalidInputError(
            f"project {project_id!r} is declared in git, so its delete takes no `force`: clear its deletion protection in its declaration first"
        )
    so = context.settings.storage_options()
    # Before the delete is recorded, so that a catalog without its OpenFGA client refuses with nothing started.
    authz = decisions.wired(context.settings, context.client)
    run = await _start_delete(record, database, token=context.token, force=force)
    async with run.handed_back_on_failure():
        writer = caller_subject(context.token)
        announced = actor_of(context.token)
        obj = fga_ids.project_object(project_id)
        retiring = _Retiring(project_id=project_id, settings=context.settings, so=so, run=run, authz=authz, writer=writer, announced=announced)
        # Filed before the revoke, so that those who lose access are told even if the delete stops after it.
        grants = announcing.grant_changes(
            await fga_reads.read_object_tuples(authz, obj) if authz is not None else [], action="grant_revoked", actor=announced, reason="project_deleted"
        )
        deleted_event = CatalogControlEvent(action="project_deleted", object_type="project", object_id=obj, actor=announced)
        deleted = Announcement(evidence=ProjectGone(project=project_id), message=ControlMessage(event=deleted_event))
        async with announcer.announcing(door="delete_project", target=obj, announcements=[deleted, *grants.values()]) as filing:
            removed = await _revoke_its_tuples(retiring)
            await _end_its_roles(retiring, announcer)
            # Ending a role writes the project's `admin_revision` tuple again, so the project is revoked once more.
            await _revoke_its_tuples(retiring)
            owed = await _end_its_records(retiring, owe=partial(filing.owe, announcement=deleted))

            log.info("project_deleted", extra={"project": project_id, "tuples_revoked": len(removed), "forced": force})
            if authz is not None:
                # Only with authorization on: the trail must not record a revoke that never ran.
                audit(
                    AuditAction.ACCESS_REVOKE,
                    AuditOutcome.SUCCESS,
                    subject=writer,
                    resource=obj,
                    grantee="*",
                    relation="*",
                    removed=len(removed),
                    reason="project_deleted",
                )
            await filing.sent(owed)
            # `project_deleted` names no person, so each one who lost access is named by an event of their own.
            await filing.send_grant_changes(grants, removed, action="grant_revoked", actor=announced, reason="project_deleted")
    answer = DeleteProjectResponse(project=project_id, tuples_revoked=len(removed))
    await converge.remember(200, answer)
    return answer


class _Retiring(BaseModel):
    """What the steps of one attempt at a project's delete share."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    project_id: str
    settings: CatalogStore
    so: StorageOptions
    run: DeleteRun
    authz: SkipValidation[OpenFgaClient | None]
    #: The caller as the audit trail and the grants name it.
    writer: str
    #: The caller as the events name it.
    announced: str | None

    @property
    def database(self) -> Database:
        """The catalog's database."""
        return self.run.database


async def _revoke_its_tuples(retiring: _Retiring) -> list[fga_writes.ClientTuple]:
    """Revoke every grant on the project, and answer those revoked.

    Runs before the row is deleted: a grant left behind on a project that is gone could not be reached by any endpoint.
    """
    if retiring.authz is None:
        return []
    await retiring.run.require_running()
    obj = fga_ids.project_object(retiring.project_id)
    return await fga_writes.revoke_object_tuples(retiring.authz, obj, actor=retiring.writer, origin="lifecycle_delete")  # noqa: TID251


async def _end_its_roles(retiring: _Retiring, announcer: Announcer) -> None:
    """Delete and announce every role of the project, with authorization off too, so that no role outlives it."""
    async with retiring.database.reading() as session:
        standing = await roles.list_roles(session, retiring.project_id)
    for role in standing:
        await retiring.run.require_running()
        ending = await announcing.role_ending(retiring.authz, role, actor=retiring.announced, reason="project_deleted")
        async with announcer.announcing(door="end_role", target=roles.role_object(role.id), announcements=ending.announcements()) as ending_filed:
            ended, owed = await role_grants.end_role(retiring.authz, role, database=retiring.database, actor=retiring.writer, owe=ending.owing(ending_filed))
            await ending.send(ending_filed, ended, owed=owed, actor=retiring.announced, reason="project_deleted")


async def _end_its_records(retiring: _Retiring, *, owe: Callable[[AsyncSession], Awaitable[OwedEvent | None]]) -> OwedEvent | None:
    """Delete the project's maintenance policy, then its row, and commit its announcement with the row's delete.

    Raises:
        ContainerHoldsError: A role was made in the project after this delete ended its roles. A catalog replica from before
            the role door held the project's row can do that while a release rolls out. Repeating the delete ends the role.
        AttemptTakenOverError: Another attempt runs the delete now, or finished it.
    """
    # A policy left behind would govern a new project created under the same id. It is deleted in the transaction that
    # confirms this attempt still runs, so an attempt taken over cannot delete the new project's policy.
    async with retiring.database.writing() as session:
        await retiring.run.require_running_in(session)
        await kept_policies.forget_policy(session, "project", retiring.project_id)
    async with retiring.database.writing() as session, waiting_at_most(session, what=f"project {retiring.project_id!r}"):
        await project_registry.hold_for_its_end(session, retiring.project_id)
        if arrived := await roles.list_roles(session, retiring.project_id):
            raise hierarchy.ContainerHoldsError(
                f"project {retiring.project_id!r} was given {len(arrived)} role(s) while it was deleted; send the delete again, which ends them",
                holds=[roles.role_object(role.id) for role in arrived],
            )
        if not await project_registry.delete_project(session, retiring.project_id, retiring.run.attempt):
            raise retiring.run.taken_over()
        # Left behind, these records would let git take back grants made on a new project under the same id.
        await declaration.forget_grants_on(session, fga_ids.project_object(retiring.project_id))
        return await owe(session)
