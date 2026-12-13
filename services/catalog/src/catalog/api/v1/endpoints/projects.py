"""``/management/v1/projects`` — first-class tenants: an explicit registry record, created in ONE operation with its tuples.

A *project* is the FGA model's tenant type (``lakehouse/governed/auth/model.fga``): warehouses hang off it
through their row's ``project``, a foreign key, and every grant cascades down from it. A project EXISTS while its row of
``rask.projects`` stands (``catalog.services.projects``), and ``POST /management/v1/projects`` writes that row AND the
creator's ``admin`` tuple in one transaction, so existence and permission cannot drift: a tenant seeded in authz alone is
one the catalog has never heard of.

Creation used to be IMPLICIT via warehouse-create, with an estate-admin bootstrap exception for the first
warehouse of a not-yet-existing project. That door is gone: the estate admin creates the PROJECT here,
then that project's admins create warehouses (``require_project_exists`` refuses a warehouse for an
unknown tenant with a 404 that names this route). One way to make a tenant.

**The list is the caller's projects, a page at a time.** The estate admin (``can_list_all_projects`` on the fixed root
object, ``settings.fga_root_object``) lists every tenant; anyone else lists the projects they are a ``member`` of (the
model folds ``admin`` into ``member``), each page's candidates batch-checked, so a membership FGA holds for a project the
registry does not know lists nothing. A page reads its candidates by key, from its token on, in their order of creation. Authorization scope ==
data scope (the ``/management/v1/events`` #12 rationale): a member sees their own tenants' names,
buckets and admins and no one else's. One tenant's detail is read by the callers the list shows it to, the
estate admin or a member of that tenant, and one git declares by the identity that reconciles the declaration; anyone
else is answered the missing tenant's 404 (:func:`get_project`). Create asks ``can_create_project`` on the root through
``door_gates.require_relation``, and a create that declares its project as git's asks ``can_declare_projects`` there.
``/management/v1/projects`` matches no resource prefix in
``route_guard.authorize``, so the router-wide gate only sets the 401/503 floor; every decision here is
audited (allow/deny/outage, #41), and an OpenFGA outage fails the list closed with 503.

**DELETE is gated differently, on purpose: ``project:<id>#can_administer``, while the tenant's own doors manage it**
(one git declares is changed only by the identity that reconciles the declaration, ``declared.admit_change``). Retiring a tenant is an act
INSIDE it, so the tenant's own admins must be able to do it without holding estate-wide privilege — and an
estate OBSERVER, whose bar is "may watch the whole estate", must not be able to delete a tenant they do not
administer. The delete itself is bottom-up: it refuses 409 while
the project still holds warehouses, naming them, and carries no ``cascade`` at all (see ``delete_project``).
Its deletion protection is set and cleared on the same authority, ``POST /management/v1/projects/{id}/protection``
([[LH-549]]), decided through :func:`administered_project`, which answers a caller who may not administer the tenant
exactly as it answers a missing one; the delete decides through :func:`project_to_delete`, which also lets the caller
who started a delete finish it ([[LH-576]]).

``admins`` comes from OpenFGA ``list_users`` (the #51 access-review primitive) on
``project:<id>#can_administer`` — EFFECTIVE admins (role assignees, nested roles, the cascade), not raw
tuples. It degrades to ``[]`` when FGA is off or unavailable (the registry-derived facts still serve;
an authz-lookup outage must not 500 the tenant list — the gate above already failed closed for callers).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Annotated, Final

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
from catalog.api.declared import Author, admit_change, author_of, declares, refuse_what_git_declares
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep
from catalog.api.pagination import ListLimit, listing_token, read_listing_token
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

# The DNS-safe id shape the whole control plane enforces — a project id doubles as an FGA object id and a
# registry filename, so a malformed one is rejected up front. SHARED (`catalog.core.identifiers`): this
# `\Z` anchor was fixed here first and the two other copies kept the `$` that lets "acme\n" through.
_ID_RE = CONTROL_ID_RE


# Per-project budget for the display-only admins lookup. A caller gives the whole request a few seconds; a slow (not
# down) OpenFGA must never spend that N-projects-over: one attempt (no retries — the wrapper's default
# bounded-retry ladder alone can exceed the budget) under a tight deadline, degrading to [] on expiry.
_ADMINS_TIMEOUT_SECONDS = 2.0

#: The estate verb of the identity that reconciles the projects git declares (ADR 0235), asked on the root object.
_DECLARES: Final = "can_declare_projects"


async def _admins_for(client: OpenFgaClient | None, settings: FgaSettings, project: str) -> list[str] | None:
    """The project's effective ``can_administer`` subjects via ``fga_reads.list_users`` (#51); ``None`` where OpenFGA did
    not answer.

    FGA off yields ``[]`` outright (on with no client wired it is the 503 every gate answers). An OpenFGA outage
    (``ServiceUnavailableError``) or a lookup blowing the per-call ``_ADMINS_TIMEOUT_SECONDS`` budget is logged and
    yields ``None``, which the answer reports as ``admins_unanswered`` beside an empty ``admins``, so the registry-derived
    facts still serve while the authz lookup is down or slow and no reader takes the empty list for a project nobody
    administers. The estate gate already ran fail-closed before this, so a degraded ``admins`` is a display gap, not an
    authz gap.
    """
    if (client := decisions.wired(settings, client)) is None:
        return []
    try:
        async with asyncio.timeout(_ADMINS_TIMEOUT_SECONDS):
            return await fga_reads.list_users(client, relation="can_administer", obj=fga_ids.project_object(project), retry=fga_resilience.ONE_ATTEMPT)
    except ServiceUnavailableError, TimeoutError:
        log.warning("project_admins_unavailable", extra={"project": project})
        return None


class Tenant(BaseModel):
    """A tenant as the registries know it: its row and the warehouses that stand in it.

    Attributes:
        record: The tenant's row.
        warehouses: The warehouses that stand in it, by id.
    """

    model_config = ConfigDict(frozen=True)

    record: ProjectRecord
    warehouses: list[ProjectWarehouse] = Field(default_factory=list)

    def response(self, admins: list[str] | None) -> ProjectResponse:
        """The tenant as its read answers it, with ``admins`` as its effective admins; ``None`` where OpenFGA did not
        answer who they are."""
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
    """Each of ``records`` with the warehouses that stand in it, read in one query."""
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
    """Mint a tenant: its row + the creator's ``admin`` tuple, in one transaction. Estate-admin gated.

    The gate is ``can_create_project`` on the fixed root object, the estate admin's. Idempotent: re-POSTing an existing
    id keeps its ``created_at``/``created_by`` and its deletion protection and re-asserts the admin tuple (a duplicate
    FGA write is a no-op), so a retry converges instead of erroring. The grant is audited and published like any other
    ACL change, only when it was actually written; what the create announces is filed before the row, so a create that
    fails after it still announces it ([[LH-576]]).

    **A create that declares the project as git's** (``managed_by: git``, ADR 0235) is gated on ``can_declare_projects``
    there instead, the verb of the identity that reconciles the estate's declaration. It seeds no admin: the project's
    admins are grants git declares. A new project is made marked; one git already declares is answered as it stands;
    one made at its doors is refused 409 and left as it stood, unless the create says ``adopt``."""
    project_id = body.id
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    claim = None if body.managed_by is None else Claim.ADOPT if body.adopt else Claim.DECLARE
    admin = object_grants.project_admin_for(context.token, body.admin) if claim is None else None
    verb = "can_create_project" if claim is None else _DECLARES
    await door_gates.require_relation(context, relation=verb, obj=context.settings.fga_root_object)
    # After the gate, so a caller the door refuses learns nothing of which issuers the deployment names.
    if body.admin is not None and admin is not None:
        fga_ids.require_a_named_issuer(fga_ids.user_object(admin), context.settings.named_idp_ids)
    # Judged before the create files what it announces, so a create refused here announces nothing.
    async with database.reading() as session:
        stands = await project_registry.get_project(session, project_id)
    if stands is not None:
        if claim is None:
            refuse_what_git_declares(stands.managed_by, obj=fga_ids.project_object(project_id), token=context.token)
        judge_claim(stands.managed_by, claim, obj=fga_ids.project_object(project_id))
    record = await establish_project(
        context.settings, context.client, announcer, database=database, project_id=project_id, admin=admin, author=author_of(context.token), claim=claim
    )
    return Tenant(record=record).response(await _admins_for(context.client, context.settings, project_id))


async def establish_project(  # noqa: PLR0913 — the project, who makes it, whom it is granted to and whether git claims it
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
    """Make project ``project_id``, or converge the one that stands; its record as written. With ``claim`` it is made, or
    taken over, as git's (``project_registry.establish``).

    What the create door does once its caller is authorized, and what the catalog does for a project git declares
    ([[XC-213]]): the project's row and, where ``admin`` names one, that person's ``admin`` tuple, written before the row
    commits and taken back from a new project whose commit is refused (ADR 0230 §6). Idempotent: an existing id keeps
    ``created_at``/``created_by`` and its deletion protection and has the admin tuple re-asserted. The grant is audited
    and published like any other ACL change, only when it was actually written; what the create announces is filed
    before the row, so a create that fails after it still announces it ([[LH-576]]).

    Raises:
        ConcurrentModificationError: The project is being deleted, or its write raced a delete.
        NotDeclaredByGitError: ``claim`` does not adopt, and the project stands unmarked.
    """
    # Two spellings of one author: the subject the audit trail and the tuples' writer name, and the actor its control
    # events name. A query of the trail by subject finds this create only under the first.
    writer, announced = (author.subject, author.actor) if author is not None else (None, None)
    obj = fga_ids.project_object(project_id)
    created = Announcement(
        evidence=ProjectStands(project=project_id),
        message=ControlMessage(event=CatalogControlEvent(action="project_created", object_type="project", object_id=obj, actor=announced)),
    )
    # `seed_project_admin` writes the admin's grant exactly when authorization is on and an admin is named.
    seeds = author is not None and admin is not None and decisions.wired(settings, client) is not None
    admin_granted = (
        announcing.grant_announcement(
            fga_writes.ClientTuple(user=fga_ids.user_object(admin), relation="admin", object=obj),
            action="grant_added",
            actor=announced,
            extra={"reason": "project_created"},
        )
        if seeds and admin is not None
        else None
    )
    filed = announcer.announcing(door="create_project", target=obj, announcements=[created, *([admin_granted] if admin_granted is not None else [])])
    async with filed as filing:

        async def owe(session: AsyncSession, new: bool, granted: bool) -> list[OwedEvent | None]:
            # Owed with the project's row and its admin's grant, so neither is announced unless both commit; a project
            # that already stood was announced when it was made, and its filing is dropped unsent.
            told = [*([created] if new else []), *([admin_granted] if granted and admin_granted is not None else [])]
            return [await filing.owe(session, announcement) for announcement in told]

        made = _Made(project_id=project_id, admin=admin, writer=writer, claim=claim)
        record, new, granted, owed = await _write_project(settings, client, database=database, made=made, owe=owe)
        log.info("project_created", extra={"project": project_id, "existing": not new})
        await filing.sent(*owed)
        # Recorded apart from the admin's grant: a project git declares seeds none, and the trail still names who made it.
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
    """A project a create makes: its id, the admin it seeds, who writes it, and git's claim on it."""

    model_config = ConfigDict(frozen=True)

    project_id: str
    admin: str | None
    writer: str | None
    claim: Claim | None


async def _write_project(
    settings: Settings,
    client: OpenFgaClient | None,
    *,
    database: Database,
    made: _Made,
    owe: Callable[[AsyncSession, bool, bool], Awaitable[list[OwedEvent | None]]],
) -> tuple[ProjectRecord, bool, bool, list[OwedEvent | None]]:
    """Write the project's row and its admin's grant, and owe what announces them, in one transaction; the project,
    whether it is new, whether the grant was written, and the events owed, which ``owe`` is told the first two of. A new
    project's grant is taken back when its create fails, as :func:`catalog.services.granted_creates.create_with_grants`
    orders it.

    Raises:
        ConcurrentModificationError: The project is being deleted, or another write held its row past the wait.
        NotDeclaredByGitError: The create claims the project for git without adopting it, and it stands unmarked.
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

    async def owing(session: AsyncSession, _record: ProjectRecord, granted: bool) -> list[OwedEvent | None]:
        return await owe(session, made_new, granted)

    return await granted_creates.create_with_grants(database, key=obj, write=write, grant=grant, stands=stands, take_back=take_back, owe=owing)


async def _sees_every_project(context: AuthzContext) -> bool:
    """Whether this caller lists every tenant: the estate admin, and every caller with FGA off, as for every gate.

    Anyone else lists the projects they are a ``member`` of, each page's candidates batch-checked ([[LH-223]]): the
    listing never asks OpenFGA which projects the caller reaches, an answer the server stops counting at its ceiling.
    Fail-closed: no client, no caller (``decisions.authorization``) and an OpenFGA outage raise, so a caller is never shown
    more, or less, than their memberships by accident.
    """
    if (authz := decisions.authorization(context)) is None:
        return True
    root = context.settings.fga_root_object
    try:
        observer = await fga_reads.check(authz.client, user=authz.subject, relation="can_list_all_projects", obj=root)
    except ServiceUnavailableError:
        audit(AuditAction.LIST_PROJECTS, AuditOutcome.FAILURE, subject=authz.subject, resource=root, reason="authz_unavailable")
        raise
    # The estate-wide listing is the disclosure the root object guards, so its decision is audited like
    # every gate; a member's listing is scoped to their own tenants.
    audit(
        AuditAction.AUTHZ,
        AuditOutcome.ALLOW if observer else AuditOutcome.DENY,
        relation="can_list_all_projects",
        subject=authz.subject,
        resource=root,
        reason="list_projects",
    )
    return observer


@management_router.get("")
async def list_projects(*, context: AuthzContextDep, database: DatabaseDep, limit: ListLimit, page_token: str | None = None) -> ProjectListing:
    """A page of the caller's tenants, in their order of creation: every tenant for the estate admin, else the ones the
    caller is a member of; and the token that resumes after it.

    ``admins`` is ``[]`` when FGA is off, and ``[]`` with ``admins_unanswered`` when the ``list_users`` lookup is
    unavailable: the registry facts still serve; the visibility decision itself fails closed (``_sees_every_project``)."""
    every = await _sees_every_project(context)

    async def fetch(after: ListingKey | None, size: int) -> list[tuple[ListingKey, ProjectRecord]]:
        async with database.reading() as session:
            return [(project_registry.listing_key(record), record) for record in await project_registry.project_page(session, after=after, limit=size)]

    async def judged_on(records: Sequence[ProjectRecord]) -> list[str | None]:
        return [fga_ids.project_object(record.id) for record in records]

    page, last = await visible_pages.judged_rows(
        None if every else decisions.authorization(context),
        relation="member",
        fetch=fetch,
        objects_of=judged_on,
        after=read_listing_token(page_token, ListingKey),
        limit=limit,
    )
    tenants = await _tenants(database, page)
    # The per-project admins lookups run CONCURRENTLY: sequential awaits would stack N × the per-call
    # budget on a slow OpenFGA (a brownout, not an outage) and blow past the caller's request deadline;
    # gathered, the worst case is ONE _ADMINS_TIMEOUT_SECONDS regardless of tenant count (each call
    # still degrades to an unanswered admins on its own expiry — see _admins_for).
    admins = await asyncio.gather(*(_admins_for(context.client, context.settings, tenant.record.id) for tenant in tenants))
    return ProjectListing(projects=[tenant.response(held) for tenant, held in zip(tenants, admins, strict=True)], page_token=listing_token(last))


@management_router.get("/{project_id}")
async def get_project(*, project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectResponse:
    """One tenant, in the list's shape, for the callers the list shows it to, the estate admin or a member of it; one
    git declares is also read by the identity that reconciles the declaration, to find where it drifted (ADR 0235).

    Anyone else is answered the missing project's 404, so the door tells no caller which project ids exist (the rule
    :func:`administered_project` states), and the trail records the refusal on each door it asked.
    """
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    root = context.settings.fga_root_object
    doors = [("can_list_all_projects", root), ("member", fga_ids.project_object(project_id))]
    refused: PermissionDeniedError | None = None
    try:
        await door_gates.require_any_relation(context, doors=doors)
    except PermissionDeniedError as exc:
        refused = exc
    async with database.reading() as session:
        record = await project_registry.get_project(session, project_id)
    if refused is not None and not (record is not None and record.managed_by == GIT and await declares(context, verb=_DECLARES)):
        raise ProjectNotFoundError(f"project not found: {project_id}") from refused
    if record is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    (tenant,) = await _tenants(database, [record])
    return tenant.response(await _admins_for(context.client, context.settings, project_id))


async def administered_project(project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The record of ``project_id``, for a caller who may change it: one who administers it
    (``project:<id>#can_administer``) while its own doors manage it, and the identity that reconciles the estate's
    declaration while git declares it (ADR 0235, ``declared.admit_change``).

    The record is read first, since the gate is on the tenant it names. NO EXISTENCE ORACLE (audit #4, the rule the
    warehouse doors follow): a caller who may not administer the project is answered exactly the missing project's 404,
    so nobody can enumerate the estate's tenants by a 404-versus-403 difference, which answering
    ``GET /management/v1/projects`` with the caller's own tenants exists to prevent; an outage or a missing caller still
    answers 503 or 401. A create
    door answers 404 for a missing parent because that is a fix its caller needs; the doors this gates have no such
    teaching to do.

    Args:
        project_id: The project the route's path names.
        context: The request's authorization context: the OpenFGA client, the settings and the caller.
        database: The catalog's database.

    Returns:
        The project.

    Raises:
        InvalidInputError: The id is not a project id.
        ProjectNotFoundError: The project is absent, or its caller does not administer it.
        PermissionDeniedError: Git declares the project, and its caller administers it without being the identity that
            reconciles the declaration.
    """
    if not _ID_RE.match(project_id):
        raise InvalidInputError(f"invalid project id {project_id!r}: must match {_ID_RE.pattern}")
    async with database.reading() as session:
        record = await project_registry.get_project(session, project_id)
    if record is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    obj = fga_ids.project_object(project_id)

    async def administers() -> None:
        try:
            await door_gates.require_relation(context, relation="can_administer", obj=obj)
        except PermissionDeniedError as exc:
            raise ProjectNotFoundError(f"project not found: {project_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=obj, verb=_DECLARES, at_its_door=administers)
    return record


async def project_to_delete(project_id: str, context: AuthzContextDep, database: DatabaseDep) -> ProjectRecord:
    """The record of ``project_id``, for its delete: a caller who administers it starts one, and once one has started,
    the caller who started it, an admin it has not reached, or the estate's owner finishes it ([[LH-576]]). A project git
    declares is deleted by the identity that reconciles the declaration, and by nobody else (ADR 0235).

    A delete writes who started it on the project's row before its first destructive step, and its revoke then takes
    that caller's own admin grant with the rest, so a retry after a later step failed is authorized by the row. The
    estate's owner, who may watch every tenant, may finish what an admin decided, so no unfinished delete outlives its
    starter. Anyone else is answered the missing project's 404, as :func:`administered_project` answers them.

    Args:
        project_id: The project the route's path names.
        context: The request's authorization context: the OpenFGA client, the settings and the caller.
        database: The catalog's database.

    Returns:
        The project, the delete it names included.

    Raises:
        InvalidInputError: The id is not a project id.
        ProjectNotFoundError: The project is absent, or its caller may not delete it.
        PermissionDeniedError: Git declares the project, and its caller could delete it were it not.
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
        doors = [("can_administer", obj)]
        if starter is not None:
            doors.append(("can_finish_project_delete", context.settings.fga_root_object))
        try:
            await door_gates.require_any_relation(context, doors=doors)
        except PermissionDeniedError as exc:
            raise ProjectNotFoundError(f"project not found: {project_id}") from exc

    await admit_change(context, manager=record.managed_by, obj=obj, verb=_DECLARES, at_its_door=may_delete)
    return record


@management_router.post("/{project_id}/release", response_model_exclude_none=True)
async def release_project(record: Annotated[ProjectRecord, Depends(administered_project)], context: AuthzContextDep, database: DatabaseDep) -> ProjectResponse:
    """Hand a project git declares back to its own doors (ADR 0235): its mark is cleared, and it keeps its warehouses,
    its data, its grants and its deletion protection. The grants the declaring identity made on it are the doors' from
    then on: its record of them is forgotten with the mark, so no later declaration takes one back as its own.

    The one way a mark ends: the identity that reconciles the estate's declaration calls it when the declaration stops
    naming the project and keeps it. A project its own doors already manage is answered as it stands.
    \f

    Args:
        record: The project, its caller admitted to change it (:func:`administered_project`).
        context: The request's authorization context.
        database: The catalog's database.

    Returns:
        The project as it stands.

    Raises:
        ProjectNotFoundError: The project is absent, its caller may not change it, or it was deleted before the write.
        PermissionDeniedError: Git declares the project, and its caller is not the identity that reconciles it.
        ContainerHoldsError: The project holds a role git declares; it stays git's.
    """
    if record.managed_by is not None:
        async with database.writing() as session:
            released = await project_registry.set_manager(session, record.id, manager=None)
            # Judged after the row's write, which waits for a declared role being made beneath it (`hold_declared`).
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
    """Arm or clear the project's deletion protection ([[LH-549]]), the lock its delete turns only with ``force=true``.

    Gated as its delete is (:func:`administered_project`): arming or clearing the lock on a tenant's destruction is the
    authority that destruction needs, as the delete door asks it. A caller without it is answered the missing project's 404, as
    the delete answers one, so the door tells nobody which tenants exist. The write is to the project's row as it stands.
    Re-arming an armed project keeps who armed it. Announced as ``project_protected`` or
    ``project_unprotected`` on every call, as the warehouse, namespace and table doors announce theirs.
    \f

    Args:
        record: The project to protect or clear, its caller admitted to change it (:func:`administered_project`).
        body: The protection to set.
        database: The catalog's database.
        token: The verified caller.
        control: Where control events go.

    Returns:
        The project's id and the protection now set.

    Raises:
        ProjectNotFoundError: The project is absent, its caller does not administer it, or it was deleted before the write.
    """
    actor = actor_of(token)
    change = ProtectionChange(protected=body.protected, by=record_actor_of(token))
    await protect_project(database, control, record.id, change=change, actor=actor, judged=record)
    return ProtectionResponse(id=record.id, protected=body.protected)


async def protect_project(  # noqa: PLR0913 — the project, the change, who makes it and the record they were admitted on
    database: Database, control: CatalogControl, project_id: str, *, change: ProtectionChange, actor: str | None, judged: ProjectRecord | None = None
) -> None:
    """Arm or clear project ``project_id``'s deletion protection and announce it, in one transaction.

    What the protection door does once its caller is authorized, and what the catalog does for a project whose
    protection drifted from what git declares ([[XC-213]]).

    Raises:
        ProjectNotFoundError: The project's row is gone.
    """
    async with database.writing() as session:
        written = await project_registry.set_protection(session, project_id, change=change, judged=judged)
        owed = (
            await owe_control(
                control,
                session,
                action="project_protected" if change.protected else "project_unprotected",
                object_type="project",
                object_id=fga_ids.project_object(project_id),
                actor=actor,
            )
            if written is not None
            else None
        )
    if written is None:
        raise ProjectNotFoundError(f"project not found: {project_id}")
    log.info("project_protection_set", extra={"project": project_id, "protected": change.protected})
    await control.send(owed)


async def _start_delete(record: ProjectRecord, database: Database, *, token: CurrentToken, force: bool) -> DeleteRun:
    """Judge a delete's start, its protection and the project's emptiness, and record on the project's row the attempt
    that runs it: the first of a delete, or a re-issue finishing one.

    The row is written before the warehouses are read, in one transaction: the write waits for every warehouse create
    and every grant holding the project (``project_registry.hold_project``, ``row_holds``), so a warehouse such a create
    commits is found here and a tuple such a grant writes is revoked with the rest, and once the delete is recorded no
    create or grant holds the project again. A refusal leaves the row as it was.

    Raises:
        ProtectedContainerError: It is protected and ``force`` is false.
        ContainerHoldsError: Warehouses name it, a warehouse deleted with its bucket's bytes kept included, which the
            problem's ``holds`` names.
        ProjectNotFoundError: Its row went meanwhile.
        ConcurrentModificationError: Its row changed since the delete read it, made again, protected or declared in git,
            or another delete of it runs (``delete_runs``); retry.
    """
    project_id = record.id
    # Protection state and the warehouse listing below are both tenant DISCLOSURE, so they run only after
    # `project_to_delete` has admitted the caller to delete this tenant.
    hierarchy.require_not_protected(record.protected, kind="project", obj_id=project_id, force=force)
    attempt = delete_runs.new_attempt()
    async with database.writing() as session, waiting_at_most(session, what=f"project {project_id!r}"):
        # Recorded before the first destructive step, so whichever step fails, the retry finds the delete and who started it.
        if await project_registry.mark_deleting(session, record, by=caller_subject(token), attempt=attempt) is None:
            if await project_registry.get_project_record(session, project_id) is None:
                raise ProjectNotFoundError(f"project not found: {project_id}")
            raise ConcurrentModificationError(f"project {project_id!r} changed while it was deleted, or another delete of it runs; retry")
        held = await warehouses.named_by(session, project_id)
        if held:
            raise _holds(project_id, held)
    return DeleteRun(kind="project", object_id=project_id, attempt=attempt, database=database)


def _holds(project_id: str, held: list[WarehouseRecord]) -> hierarchy.ContainerHoldsError:
    """The refusal of a delete of ``project_id`` while ``held`` name it: what each is, and the door that removes it."""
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
    """Retire a tenant: refuse while warehouses name it, else revoke its tuples, end its roles and its maintenance policy,
    and drop its row.

    Gated on ``project:<id>#can_administer`` while its own doors manage it, the tenant's OWN admin bar: the rungs that
    open its reads, the estate observer's and membership, retire nothing (module docstring). Order, fail-closed and each step earning the next:
    id shape (400) → existence and authz (both 404, :func:`project_to_delete`) → deletion protection (409) →
    emptiness (409) → the delete recorded on the project's row → revoke tuples → end its roles → end its maintenance
    policy → delete its row → audit + event.

    **A delete that failed part-way is finished by asking again** ([[LH-576]]): the row names the caller who started
    it, whose own admin grant the revoke takes, and :func:`project_to_delete` lets that caller, an admin the revoke has
    not reached, or the estate's owner finish it. Every later step is idempotent, and each attempt judges the protection
    and emptiness again as it records itself on the row: from the first record on, the project is absent to every other
    door (``project_registry.get_project``), so no warehouse, role or grant is made for it meanwhile.

    **One attempt runs it at a time** (``delete_runs``): a second delete while one runs is told to retry, and an attempt
    another took over past its lease changes nothing more and answers 409.

    **Its roles go with it** ([[LH-557]]): a role belongs to one project and holds no data, so it is no content to
    empty first. Each is ended as its own delete door ends it (every tuple naming it and on it, then its row), so no
    role of a retired tenant keeps a grant.

    **Emptiness is bottom-up**: a project that warehouses name refuses 409 and NAMES them, one deleted with its bucket's
    bytes kept among them, which its purge removes — a refusal that does not say what blocks it just moves the search to
    the user. The database holds the same rule: a warehouse names its project by a foreign key. **There is deliberately no ``cascade`` parameter on this route at all.** A project cascade would
    reach warehouses, and a warehouse's own delete can purge a bucket; one request must never be able to
    destroy a tenant's storage transitively. Emptying goes one rung at a time through
    ``DELETE /management/v1/warehouses/{id}``, where the purge is its own separate opt-in.

    ``force=true`` overrides deletion PROTECTION only (Decision 5) — the FGA gate above ran first and runs
    identically with or without it, so forcing cannot delete a project the caller may not administer.
    \f

    Args:
        project_id: The project to retire.
        keyed: The caller's `Idempotency-Key`, when it sent one.
        context: The request's authorization context: the OpenFGA client, the settings and the caller.
        announcer: Where what it announces is filed and sent.
        force: Delete it though it is protected.

    Returns:
        The retired project and how many tuples went with it.

    Raises:
        PermissionDeniedError: Git declares it, and its caller is not the identity that reconciles the declaration.
        ProtectedContainerError: It is protected and ``force`` is false.
        ContainerHoldsError: Warehouses name it, which the problem's ``holds`` names.
        ConcurrentModificationError: Another delete of it runs, or took this one over (:class:`AttemptTakenOverError`), or
            its row changed since it was read; retry.
        ServiceUnavailableError: The catalog's database or the store did not answer, or OpenFGA could not revoke its
            tuples; a delete recorded by then is finished by a retry.
    """
    # Asked before the record is read: a replay under the caller's key answers the first delete and reads nothing, so a
    # project registered under the id since is never the one a resent delete removes.
    converge = await keyed.begin(target=fga_ids.project_object(project_id), takeover="unknown")
    if converge.replay is not None:
        return DeleteProjectResponse.model_validate(converge.replay.body)
    record = await project_to_delete(project_id, context, database)
    if record.managed_by == GIT and force:
        # Only the identity that reconciles the declaration reaches here: its delete ends an unprotected project.
        raise InvalidInputError(
            f"project {project_id!r} is declared in git, so its delete takes no `force`: clear its deletion protection in its declaration first"
        )
    so = context.settings.storage_options()
    # Asked before the delete is recorded, so a deployment whose client is not wired refuses with nothing started.
    authz = decisions.wired(context.settings, context.client)
    run = await _start_delete(record, database, token=context.token, force=force)
    async with run.handed_back_on_failure():
        # The caller who retired the tenant, in the two spellings `establish_project` names its author by: the subject the
        # audit trail and the revoked tuples' writer name, and the actor its control events name; on a stack that verifies
        # no caller, `anonymous` in both (`lakehouse.naming.ANONYMOUS`), never a service that did not act.
        writer = caller_subject(context.token)
        announced = actor_of(context.token)
        obj = fga_ids.project_object(project_id)
        retiring = _Retiring(project_id=project_id, settings=context.settings, so=so, run=run, authz=authz, writer=writer, announced=announced)
        # Whom the revoke reaches is read and filed before it reaches them, so a failure after it still tells them ([[LH-576]]).
        grants = announcing.grant_changes(
            await fga_reads.read_object_tuples(authz, obj) if authz is not None else [], action="grant_revoked", actor=announced, reason="project_deleted"
        )
        deleted_event = CatalogControlEvent(action="project_deleted", object_type="project", object_id=obj, actor=announced)
        deleted = Announcement(evidence=ProjectGone(project=project_id), message=ControlMessage(event=deleted_event))
        async with announcer.announcing(door="delete_project", target=obj, announcements=[deleted, *grants.values()]) as filing:
            removed = await _revoke_its_tuples(retiring)
            await _end_its_roles(retiring, announcer)
            # A role's ending moves its project's `admin_revision` (`project_admins.withdraw`), bookkeeping no grant
            # reads and nobody is told of, so the project's tuples are revoked once more after its last role ended.
            await _revoke_its_tuples(retiring)
            # The revoke removes every tuple whose OBJECT is `project:<id>` (the admin/member grants), and each role's end every
            # tuple on and naming that role, its `project` edge among them. Tuples where the project is the USER are otherwise
            # `warehouse:X#project@project:<id>`: none can survive here, because the emptiness refusal above proves no warehouse
            # names this project, and a warehouse's delete revokes its own tuples (that edge among them) before its row ends.
            owed = await _end_its_records(retiring, owe=partial(filing.owe, announcement=deleted))

            log.info("project_deleted", extra={"project": project_id, "tuples_revoked": len(removed), "forced": force})
            if authz is not None:
                # Mirrors create_project's grant audit, and only when the revoke really ran: an FGA-off stack must
                # not fabricate a compliance record for a revocation that never happened. The revoke is
                # subject-agnostic by design (it deletes EVERY tuple on the object), so the grantee is the wildcard
                # and `removed` carries the magnitude.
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
            # TELL EVERYONE WHO JUST LOST IT. `project_deleted` names the project and nobody in it, so the admins and members who
            # can no longer see their own work would find out by hitting a 403, the failure `grant_revoked` exists to prevent.
            # A structural edge names no person: `grant_changes` keeps a principal (`user:<principal>`) or a userset
            # (`role:x#assignee`, which the lane expands), never a `project`/`parent`/`child` edge whose user is an object.
            await filing.send_grant_changes(grants, removed, action="grant_revoked", actor=announced, reason="project_deleted")
    answer = DeleteProjectResponse(project=project_id, tuples_revoked=len(removed))
    await converge.remember(200, answer)
    return answer


class _Retiring(BaseModel):
    """The project a delete retires, the store its records are in, the attempt running the delete on the database, and who
    retires it, in both spellings."""

    # `arbitrary_types_allowed` for `authz`: an OpenFgaClient is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    project_id: str
    settings: CatalogStore
    so: StorageOptions
    run: DeleteRun
    # An OpenFGA client is opaque: what the door was handed is what it uses, a stand-in in a test included.
    authz: SkipValidation[OpenFgaClient | None]
    writer: str
    announced: str | None

    @property
    def database(self) -> Database:
        """The catalog's database, which holds the project's row."""
        return self.run.database


async def _revoke_its_tuples(retiring: _Retiring) -> list[fga_writes.ClientTuple]:
    """Revoke every tuple on the retiring project, while its attempt still runs the delete; the tuples revoked.

    Tuples first, record last: a revoke that fails (an OpenFGA outage, 503) leaves the tenant fully described and
    re-deletable, where the opposite order would strand grants on a project no door can name.
    """
    if retiring.authz is None:
        return []
    await retiring.run.require_running()
    obj = fga_ids.project_object(retiring.project_id)
    return await fga_writes.revoke_object_tuples(retiring.authz, obj, actor=retiring.writer, origin="lifecycle_delete")  # noqa: TID251


async def _end_its_roles(retiring: _Retiring, announcer: Announcer) -> None:
    """End every role of the retiring project, each announced as its own delete door announces it, while its attempt still
    runs the delete."""
    # Each role is ended as its own delete door ends it, with authorization off too, so no row outlives its project.
    async with retiring.database.reading() as session:
        standing = await roles.list_roles(session, retiring.project_id)
    for role in standing:
        await retiring.run.require_running()
        ending = await announcing.role_ending(retiring.authz, role, actor=retiring.announced, reason="project_deleted")
        async with announcer.announcing(door="end_role", target=roles.role_object(role.id), announcements=ending.announcements()) as ending_filed:
            ended, owed = await role_grants.end_role(retiring.authz, role, database=retiring.database, actor=retiring.writer, owe=ending.owing(ending_filed))
            await ending.send(ending_filed, ended, owed=owed, actor=retiring.announced, reason="project_deleted")


async def _end_its_records(retiring: _Retiring, *, owe: Callable[[AsyncSession], Awaitable[OwedEvent | None]]) -> OwedEvent | None:
    """End the retiring project's maintenance policy, then its row, whose delete deletes its label definitions, while its attempt still
    runs the delete; what ``owe`` wrote in the transaction that deletes the row, so the project's end and its announcement
    commit together.

    Raises:
        AttemptTakenOverError: Another attempt runs the delete now, or ended it.
    """
    # Its maintenance policy goes before its row ([[LH-562]]): a project created again under the id is another tenant,
    # and a policy kept for the id would govern that tenant's buckets as soon as it named them. The policy's row is ended
    # in the transaction whose update renews the attempt and locks the project's row, so a delete taken over ends none of a
    # project made again since.
    async with retiring.database.writing() as session:
        await retiring.run.require_running_in(session)
        await kept_policies.forget_policy(session, "project", retiring.project_id)
    async with retiring.database.writing() as session:
        if not await project_registry.delete_project(session, retiring.project_id, retiring.run.attempt):
            raise retiring.run.taken_over()
        # With its row, in one transaction: a project made again under the id is another tenant, and a rung handed out
        # on it at a door is not the declaring identity's to take back by a record of the one that ended.
        await declaration.forget_grants_on(session, fga_ids.project_object(retiring.project_id))
        return await owe(session)
