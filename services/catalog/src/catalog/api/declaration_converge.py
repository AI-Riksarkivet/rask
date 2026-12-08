"""The tick that converges the estate's tenants onto what git declares ([[XC-213]], ADR 0206).

The chart renders ``catalog.declared`` into a file the catalog mounts (``catalog.services.declaration``). Each tick
makes what the declaration names and is missing, corrects what drifted, releases what git stopped declaring, and
writes and revokes the tuples it asks for. Every change goes through the function the object's own door calls, so it
is audited and announced as a door's is, authored by the declaration. The catalog is the reconciler because it is
already the authorization store's only client: converging adds no workload and no identity.

It runs on the catalog's own timer (`catalog.api.timers`), once a window whatever the replica count; a tick that
overlaps another all the same repeats idempotent writes (registry rows the database arbitrates, a grant recorded once,
tuple writes that ignore duplicates).

One object's failure is logged and counted and leaves every other object to this tick; the next tick tries again.
A declaration that cannot be read converges nothing and releases nothing.
"""

import logging
from collections.abc import Awaitable, Callable
from functools import partial

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from pydantic import BaseModel, Field

from catalog.api import announcing
from catalog.api.announcing import Announcer, get_announcer
from catalog.api.authz import decisions, hierarchy, warehouse_grants
from catalog.api.authz.context import AuthzContext
from catalog.api.declared import DECLARATION
from catalog.api.dependencies import Resolver, get_database, get_fga_client, get_vendor
from catalog.api.ticks import Tick
from catalog.api.v1.endpoints import projects as project_doors
from catalog.api.v1.endpoints import warehouses as warehouse_doors
from catalog.core.config import Settings
from catalog.core.vending import CredentialVendor
from catalog.schemas import CreateWarehouseRequest, DeleteProfile
from catalog.services import declaration, project_admins, roles, warehouses
from catalog.services import projects as project_registry
from catalog.services.declaration import Declaration, DeclaredProject, DeclaredWarehouse, GrantTuple
from catalog.services.owed_control import CatalogControl
from catalog.services.registries import GIT, Claim, ProtectionChange
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes
from lakehouse.process.request_commits import commits_within
from lakehouse.records import warehouse_records
from lakehouse.records.project_records import standing_projects
from lakehouse.records.warehouse_records import DeleteMode, WarehouseRecord, WarehouseStatus


log = logging.getLogger(__name__)

_failed = metrics.get_meter("lance.catalog").create_counter(
    "catalog.declaration_converge.failed",
    unit="{object}",
    description="Objects of the mounted declaration a converge tick could not make or correct; the next tick tries again.",
)
_PROTECTED_BY = ProtectionChange(protected=True, by=DECLARATION.actor)
_UNPROTECTED_BY = ProtectionChange(protected=False, by=DECLARATION.actor)


class ConvergeTick(BaseModel):
    """What one tick did."""

    skipped: bool = False
    #: Each project and warehouse made or corrected, as ``project:<id>`` / ``warehouse:<id>``.
    converged: list[str] = Field(default_factory=list)
    #: Each project and warehouse git stopped declaring, and each role released with them, now its own doors' to change.
    released: list[str] = Field(default_factory=list)
    grants_written: int = 0
    grants_revoked: int = 0
    #: What could not be converged this tick.
    failed: list[str] = Field(default_factory=list)


class _Converger:
    """One tick's work: the collaborators a door would be handed, and the tick it fills in."""

    def __init__(
        self,
        request: Request,
        settings: Settings,
        *,
        client: OpenFgaClient | None,
        database: Database,
        control: CatalogControl,
        announcer: Announcer,
        vendor: CredentialVendor,
    ) -> None:
        self._request = request
        self._settings = settings
        self._client = decisions.wired(settings, client)
        self._database = database
        self._control = control
        self._announcer = announcer
        self._vendor = vendor
        self.tick = ConvergeTick()

    async def run(self, declared: Declaration) -> ConvergeTick:
        """Converge the estate onto ``declared``: projects, then the warehouses in them, then what git released, then grants."""
        for project in declared.projects:
            await self._attempt(fga_ids.project_object(project.id), partial(self._project, project))
        for warehouse in declared.warehouses:
            await self._attempt(fga_ids.warehouse_object(warehouse.id), partial(self._warehouse, warehouse))
        await self._attempt("release", partial(self._release, declared))
        await self._attempt("grants", partial(self._grants, declared))
        return self.tick

    async def _attempt(self, what: str, step: Callable[[], Awaitable[None]]) -> bool:
        """Run ``step``; whether it ran to its end."""
        try:
            await step()
        except Exception:  # noqa: BLE001 — one object's failure leaves every other object to this tick
            log.warning("declaration_converge_failed", extra={"object": what}, exc_info=True)
            _failed.add(1, {"lance.catalog.object": what})
            self.tick.failed.append(what)
            return False
        return True

    async def _project(self, declared: DeclaredProject) -> None:
        async with self._database.reading() as session:
            record = await project_registry.get_project(session, declared.id)
        changed = False
        if record is None:
            record = await project_doors.establish_project(
                self._settings,
                self._client,
                self._announcer,
                database=self._database,
                project_id=declared.id,
                admin=None,
                author=DECLARATION,
                # Born git's in the write that makes it, as the converge takes over one that stands below.
                claim=Claim.ADOPT,
            )
            changed = True
        if record.protected != declared.protected:
            change = _PROTECTED_BY if declared.protected else _UNPROTECTED_BY
            await project_doors.protect_project(self._database, self._control, declared.id, change=change, actor=DECLARATION.actor)
            changed = True
        if record.managed_by != GIT:
            async with self._database.writing() as session:
                await project_registry.set_manager(session, declared.id, manager=GIT)
            changed = True
        if changed:
            self.tick.converged.append(fga_ids.project_object(declared.id))

    async def _warehouse(self, declared: DeclaredWarehouse) -> None:
        async with self._database.reading() as session:
            record = await warehouse_records.get_warehouse(session, declared.id)
        if record is not None and record.project != declared.project:
            # Refused before its status, protection or mark is touched: converging it would quarantine or lock one
            # project's warehouse on the word of a declaration that places it in another.
            raise InvalidInputError(
                f"warehouse {declared.id!r} stands in project {record.project!r} and git declares it in {declared.project!r}: "
                "a warehouse does not move between projects"
            )
        changed = False
        # The mark is written with the warehouse's row, its catalog row and its grants, so a warehouse whose establish
        # failed is established again by the next tick and is not locked meanwhile.
        if record is None or record.managed_by != GIT or _spec_drifted(record, declared):
            body = CreateWarehouseRequest(
                id=declared.id,
                project=declared.project,
                bucket=declared.bucket,
                delete_profile=declared.delete_profile or DeleteProfile(mode=DeleteMode.ESTATE),
                managed_by=GIT,
                adopt=True,
            )
            wanted = warehouse_doors.wanted_warehouse(self._settings, body)
            await hierarchy.require_project_exists(self._database, declared.project)
            # Under the deadline a door's create meets: a bucket it provisions is claimed by a row whose commit began
            # within the deadline, or by none, which the drift report relies on to leave only a young bucket unjudged.
            with commits_within(self._settings.request_deadline_seconds):
                record = await warehouse_doors.establish_warehouse(
                    self._request,
                    AuthzContext(client=self._client, settings=self._settings, token=None),
                    body,
                    wanted=wanted,
                    database=self._database,
                    control=self._control,
                    vendor=self._vendor,
                    author=DECLARATION,
                )
            changed = True
        status = WarehouseStatus.ACTIVE if declared.active else WarehouseStatus.DEACTIVATED
        if record.is_deactivated != (status is WarehouseStatus.DEACTIVATED):
            await warehouse_doors.change_warehouse_status(self._database, self._control, declared.id, status=status, actor=DECLARATION.actor)
            changed = True
        if record.protected != declared.protected:
            change = _PROTECTED_BY if declared.protected else _UNPROTECTED_BY
            await warehouse_doors.protect_warehouse(
                self._database, self._control, declared.id, project=declared.project, change=change, actor=DECLARATION.actor
            )
            changed = True
        if changed:
            self.tick.converged.append(fga_ids.warehouse_object(declared.id))

    async def _release(self, declared: Declaration) -> None:
        """Hand back to its own doors each project and warehouse git stopped declaring; its data and grants stay.

        Only while the declaration names no declaring identity (ADR 0235). Where it names one, that identity also marks
        what this declaration never lists, and each of those is released at its own release door. Every role git
        declares is that identity's, so with none named each goes back to its project's role doors, in the transaction
        that releases the projects: no declared role is left in a project its doors may delete, or with nobody who may
        fill it.
        """
        if declared.names_declaring_identity:
            return
        async with self._database.writing() as session:
            projects = await project_registry.release_undeclared(session, [project.id for project in declared.projects])
            released = await warehouses.release_undeclared(session, [warehouse.id for warehouse in declared.warehouses])
            ended = await roles.release_declared(session)
        self.tick.released.extend([*map(fga_ids.project_object, projects), *map(fga_ids.warehouse_object, released), *map(roles.role_object, ended)])

    async def _grants(self, declared: Declaration) -> None:
        """Write each declared tuple the store lacks, and revoke each one written from a declaration git no longer makes.

        A declared tuple the store already holds is left as it is and is not recorded: somebody made it at a door, and
        it is theirs when git stops declaring it.

        The admins of a project git stopped declaring are not revoked: a released project is its doors' as it stands,
        its people included, so its admins are handed over by forgetting that the declaration wrote them.

        Nothing is revoked on an object whose grant failed this tick, so a principal git replaced keeps its rungs until
        its successor holds them: moving the estate's administrator never leaves the estate with none between ticks.
        """
        if self._client is None:
            return
        wanted = self._wanted(declared)
        async with self._database.reading() as session:
            recorded = await declaration.recorded_grants(session)
            standing = await standing_projects(session)
        held = {obj: await _held(self._client, obj) for obj in sorted({grant.object for grant in wanted | recorded})}
        ungranted: set[str] = set()
        for grant in sorted(wanted, key=_order):
            if (grant.user, grant.relation) in held[grant.object]:
                continue
            if not await self._attempt(f"grant:{grant.object}#{grant.relation}", partial(self._grant, self._client, grant)):
                ungranted.add(grant.object)
        released = {fga_ids.project_object(record.id) for record in standing if not record.is_being_deleted} - {
            fga_ids.project_object(project.id) for project in declared.projects
        }
        for grant in sorted(recorded - wanted, key=_order):
            if grant.object in ungranted:
                continue
            if grant.relation == project_admins.ADMIN and grant.object in released:
                await self._forget(grant)
                continue
            await self._attempt(f"revoke:{grant.object}#{grant.relation}", partial(self._revoke, self._client, grant))
        for obj in self._estate_objects:
            await self._attempt(f"own:{obj}", partial(self._revoke_undeclared_own_roles, self._client, obj, wanted))

    @property
    def _estate_objects(self) -> tuple[str, str]:
        """The estate root and the estate's own warehouse, which stand with no registry record."""
        return self._settings.fga_root_object, self._settings.fga_default_warehouse_object

    def _wanted(self, declared: Declaration) -> set[GrantTuple]:
        """What the declaration asks for, and the maintainer rung on the estate's own warehouse.

        Every registered warehouse's maintainers are written with it and converged at boot (``warehouse_grants.cascade_tuples``);
        the estate's own warehouse has no record to be written with, so its maintainers converge here, from the same setting.
        """
        root, estate_warehouse = self._estate_objects
        maintainers = {
            GrantTuple(user=t.user, relation=t.relation, object=t.object) for t in warehouse_grants.maintainer_tuples(self._settings, estate_warehouse)
        }
        return declared.tuples(root=root, estate_warehouse=estate_warehouse) | maintainers

    async def _revoke_undeclared_own_roles(self, client: OpenFgaClient, obj: str, wanted: set[GrantTuple]) -> None:
        """Take back from the release's own accounts each machine role on ``obj`` git does not declare.

        The release's accounts are its own (``LANCE_OWN_ACCOUNTS``): no door grants one a machine role on the estate, so
        a role git stopped declaring is revoked whether or not this ledger wrote it. A role naming any other principal
        was granted at a door and stays ([[LH-563]]).
        """
        own = warehouse_grants.own_users(self._settings)
        if not own:
            return
        declared = [grant.client_tuple for grant in wanted if grant.object == obj]
        for relation in sorted(fga_model.machine_relations(obj.partition(":")[0])):
            revoked = await fga_writes.revoke_undeclared(  # noqa: TID251 — the declaration's revoking site
                client, declared, obj=obj, relation=relation, own=own, actor=DECLARATION.subject, origin="declaration"
            )
            for gone in revoked:
                await self._forget(GrantTuple(user=gone.user, relation=gone.relation, object=gone.object))
            self.tick.grants_revoked += len(revoked)

    async def _grant(self, client: OpenFgaClient, grant: GrantTuple) -> None:
        if not await self._stands(grant.object):
            raise LookupError(f"{grant.object} has no registry record, so no grant on it is written")
        # Read again right before the record: a tuple somebody made at a door since the tick's first read is theirs,
        # and recording it would have the declaration revoke it later. What remains is a door's grant landing between
        # this read and the record below, one store write wide.
        if (grant.user, grant.relation) in await _held(client, grant.object):
            return
        # Recorded before the tuple: a tuple written and never recorded would outlive its declaration.
        async with self._database.writing() as session:
            await declaration.record_grant(session, grant, source=declaration.CONVERGE)
        told = announcing.grant_announcement(grant.client_tuple, action="grant_added", actor=DECLARATION.actor, extra={"reason": "declared"})
        async with self._announcer.announcing(door="declaration_converge", target=grant.object, announcements=[told]) as filing:
            if grant.relation == project_admins.ADMIN and grant.object.startswith("project:"):
                # With the project's revision, as the members door grants it: who administers the project changes.
                await project_admins.confer(client, grant.client_tuple, actor=DECLARATION.subject, origin="declaration")
            else:
                await fga_writes.write_tuples(client, [grant.client_tuple], actor=DECLARATION.subject, origin="declaration")  # noqa: TID251
            await filing.send(told)
        self.tick.grants_written += 1

    async def _revoke(self, client: OpenFgaClient, grant: GrantTuple) -> None:
        told = announcing.grant_announcement(grant.client_tuple, action="grant_revoked", actor=DECLARATION.actor, extra={"reason": "undeclared"})
        async with self._announcer.announcing(door="declaration_converge", target=grant.object, announcements=[told]) as filing:
            if grant.relation == project_admins.ADMIN and grant.object.startswith("project:"):
                # Through the members door's own rule, which keeps a project administered.
                await project_admins.withdraw(client, [grant.client_tuple], actor=DECLARATION.subject, origin="declaration")
            else:
                await fga_writes.delete_tuples(client, [grant.client_tuple], actor=DECLARATION.subject, origin="declaration")  # noqa: TID251
            await filing.send(told)
        await self._forget(grant)
        self.tick.grants_revoked += 1

    async def _forget(self, grant: GrantTuple) -> None:
        async with self._database.writing() as session:
            await declaration.forget_grant(session, grant, source=declaration.CONVERGE)

    async def _stands(self, obj: str) -> bool:
        if obj in self._estate_objects:
            return True
        kind, _, object_id = obj.partition(":")
        async with self._database.reading() as session:
            if kind == "project":
                return await project_registry.get_project(session, object_id) is not None
            return await warehouse_records.get_warehouse(session, object_id) is not None


async def _held(client: OpenFgaClient, obj: str) -> set[tuple[str, str]]:
    """Each ``(user, relation)`` the store holds on ``obj``."""
    return {(held.user, held.relation) for held in await fga_reads.read_object_tuples(client, obj)}


def _order(grant: GrantTuple) -> tuple[str, str, str]:
    return grant.object, grant.relation, grant.user


def _spec_drifted(record: WarehouseRecord, declared: DeclaredWarehouse) -> bool:
    """Whether a standing warehouse's bucket or delete profile differs from what git declares of it.

    A declaration naming no profile and one naming the estate's ask for the same row: one keeping no profile of its own.
    """
    profile = declared.delete_profile
    mode = None if profile is None or profile.mode is DeleteMode.ESTATE else profile.mode
    grace = None if profile is None else profile.grace_days
    return (record.bucket, record.delete_mode, record.trash_grace_days) != (declared.bucket or declared.id, mode, grace)


async def tick(ctx: Tick) -> ConvergeTick:
    """Converge the estate's tenants onto the mounted declaration; a deployment that mounts none converges nothing."""
    request, settings = ctx.request, ctx.settings
    if not settings.declaration_file:
        return ConvergeTick(skipped=True)
    try:
        declared = await run_in_threadpool(declaration.load, settings.declaration_file)
    except declaration.DeclarationUnreadableError:
        log.error("declaration_unreadable", extra={"path": settings.declaration_file}, exc_info=True)
        _failed.add(1, {"lance.catalog.object": "declaration"})
        return ConvergeTick(failed=["declaration"])
    client = await get_fga_client(request)
    database = await get_database(request)
    # A door's announcer, for a change no caller made: the tick's scope carries no originator and no bearer.
    resolver = Resolver(request, settings)
    announcer = await get_announcer(
        request,
        settings=settings,
        client=client,
        database=database,
        resolver=resolver,
        control=ctx.control,
    )
    converger = _Converger(request, settings, client=client, database=database, control=ctx.control, announcer=announcer, vendor=await get_vendor(request))
    converged = await converger.run(declared)
    if converged.converged or converged.released or converged.grants_written or converged.grants_revoked or converged.failed:
        log.info("declaration_converged", extra=converged.model_dump())
    return converged
