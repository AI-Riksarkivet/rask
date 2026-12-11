"""The tick that converges the estate's own grants onto what git declares ([[XC-011]], ADR 0235 §3).

The chart renders the estate declaration into a file the catalog mounts (``catalog.services.declaration``): the estate's
administrators and the roles the release's services hold on its root. Each tick writes the tuples it asks for and
revokes those git stopped declaring, and, while it names no declaring identity, hands back to their doors whatever an
identity that held the role marked as git's. The declaring identity's own role, ``operator`` on the root, is git's
alone, so each tick takes it from every holder git does not name. Every grant goes through the writes a door makes, so it is audited and
announced as a door's is, authored by the declaration. The catalog is the reconciler because it is already the
authorization store's only client: converging adds no workload and no identity, and the identity that declares the
estate's tenants (the rask operator) cannot grant itself the role it does so under.

It runs on the catalog's own timer (`catalog.api.timers`), once a window whatever the replica count; a tick that
overlaps another all the same repeats idempotent writes (a grant recorded once, tuple writes that ignore duplicates).

One grant's failure is logged and counted and leaves every other grant to this tick; the next tick tries again. A
declaration that cannot be read converges nothing and releases nothing.
"""

import logging
from collections.abc import Awaitable, Callable
from functools import partial

from fastapi.concurrency import run_in_threadpool
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from pydantic import BaseModel, Field

from catalog.api import announcing
from catalog.api.announcing import Announcer, get_announcer
from catalog.api.authz import decisions, warehouse_grants
from catalog.api.declared import DECLARATION
from catalog.api.dependencies import Resolver, get_database, get_fga_client
from catalog.api.ticks import Tick
from catalog.core.config import Settings
from catalog.services import declaration, roles, warehouses
from catalog.services import projects as project_registry
from catalog.services.declaration import Declaration, GrantTuple
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes


log = logging.getLogger(__name__)

_failed = metrics.get_meter("lance.catalog").create_counter(
    "catalog.declaration_converge.failed",
    unit="{object}",
    description="Grants of the mounted estate declaration a converge tick could not write or revoke; the next tick tries again.",
)


class ConvergeTick(BaseModel):
    """What one tick did."""

    skipped: bool = False
    #: Each project, warehouse and role handed back to its doors because git names no declaring identity any more.
    released: list[str] = Field(default_factory=list)
    grants_written: int = 0
    grants_revoked: int = 0
    #: What could not be converged this tick.
    failed: list[str] = Field(default_factory=list)


class _Converger:
    """One tick's work: the collaborators a door would be handed, and the tick it fills in."""

    def __init__(self, settings: Settings, *, client: OpenFgaClient | None, database: Database, announcer: Announcer) -> None:
        self._settings = settings
        self._client = decisions.wired(settings, client)
        self._database = database
        self._announcer = announcer
        self.tick = ConvergeTick()

    async def run(self, declared: Declaration) -> ConvergeTick:
        """Converge the estate onto ``declared``: what git released first, then the grants."""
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

    async def _release(self, declared: Declaration) -> None:
        """Hand back to its own doors every project, warehouse and role marked git's while git names no declaring identity.

        Only the declaring identity marks an object git's (ADR 0235), and it releases each at its own release door when
        its resource goes. With the role declared to no account any more, nothing would ever release what it marked, so
        each goes back to its doors here, its data and grants kept, the roles in the transaction that releases the
        projects: no declared role is left in a project its doors may delete, or with nobody who may fill it. Its record
        of the rungs it granted goes with the marks, on every object, so each rung is the doors' to revoke and no
        principal is held as git's by a record nobody would act on.
        """
        if declared.names_declaring_identity:
            return
        async with self._database.writing() as session:
            projects = await project_registry.release_marked(session)
            released = await warehouses.release_marked(session)
            ended = await roles.release_declared(session)
            await declaration.forget_identity_grants(session)
        self.tick.released.extend([*map(fga_ids.project_object, projects), *map(fga_ids.warehouse_object, released), *map(roles.role_object, ended)])

    async def _grants(self, declared: Declaration) -> None:
        """Write each declared tuple the store lacks, and revoke each one written from a declaration git no longer makes.

        A declared tuple the store already holds is left as it is and is not recorded: somebody made it at a door, and
        it is theirs when git stops declaring it.

        Nothing is revoked on an object whose grant failed this tick, so a principal git replaced keeps its rungs until
        its successor holds them: moving the estate's administrator never leaves the estate with none between ticks.
        """
        if self._client is None:
            return
        wanted = self._wanted(declared)
        async with self._database.reading() as session:
            recorded = await declaration.recorded_grants(session)
        held = {obj: await _held(self._client, obj) for obj in sorted({grant.object for grant in wanted | recorded})}
        ungranted: set[str] = set()
        for grant in sorted(wanted, key=_order):
            if (grant.user, grant.relation) in held[grant.object]:
                continue
            if not await self._attempt(f"grant:{grant.object}#{grant.relation}", partial(self._grant, self._client, grant)):
                ungranted.add(grant.object)
        for grant in sorted(recorded - wanted, key=_order):
            if grant.object in ungranted:
                continue
            await self._attempt(f"revoke:{grant.object}#{grant.relation}", partial(self._revoke, self._client, grant))
        for obj in self._estate_objects:
            await self._attempt(f"own:{obj}", partial(self._revoke_undeclared_own_roles, self._client, obj, wanted))
        root = self._settings.fga_root_object
        if root not in ungranted:
            await self._attempt(f"declaring:{root}", partial(self._revoke_undeclared_declaring_role, self._client, wanted))

    @property
    def _estate_objects(self) -> tuple[str, str]:
        """The estate root and the estate's own warehouse, the only objects the declaration grants on."""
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

    async def _revoke_undeclared_declaring_role(self, client: OpenFgaClient, wanted: set[GrantTuple]) -> None:
        """Take ``operator`` on the estate root from every holder the declaration does not name, whatever its shape.

        The declaration is the role's only writer: the raw tuple door refuses a write of it on the root
        (``access_admin._refuse_the_role_git_names``) and no other door writes it, so a holder git does not name was
        made by none of the doors, and none of them would take it back. Every such holder goes, a user or a userset
        alike, as a revoke git made is announced. Nothing is taken while this tick could not grant the root, so moving
        the role never leaves the estate with no declaring identity between ticks.
        """
        root = self._settings.fga_root_object
        kept = {grant.user for grant in wanted if (grant.relation, grant.object) == (declaration.DECLARING_ROLE, root)}
        held = await fga_reads.read_all_tuples(client, obj=root, relation=declaration.DECLARING_ROLE)
        for stray in sorted({found.user for found in held} - kept):
            await self._revoke(client, GrantTuple(user=stray, relation=declaration.DECLARING_ROLE, object=root))

    async def _grant(self, client: OpenFgaClient, grant: GrantTuple) -> None:
        # Read again right before the record: a tuple somebody made at a door since the tick's first read is theirs,
        # and recording it would have the declaration revoke it later. What remains is a door's grant landing between
        # this read and the record below, one store write wide.
        if (grant.user, grant.relation) in await _held(client, grant.object):
            return
        # Recorded before the tuple: a tuple written and never recorded would outlive its declaration.
        async with self._database.writing() as session:
            await declaration.record_grant(session, grant, source=declaration.CONVERGE, written=True)
        told = announcing.grant_announcement(grant.client_tuple, action="grant_added", actor=DECLARATION.actor, extra={"reason": "declared"})
        async with self._announcer.announcing(door="declaration_converge", target=grant.object, announcements=[told]) as filing:
            await fga_writes.write_tuples(client, [grant.client_tuple], actor=DECLARATION.subject, origin="declaration")  # noqa: TID251
            await filing.send(told)
        self.tick.grants_written += 1

    async def _revoke(self, client: OpenFgaClient, grant: GrantTuple) -> None:
        told = announcing.grant_announcement(grant.client_tuple, action="grant_revoked", actor=DECLARATION.actor, extra={"reason": "undeclared"})
        async with self._announcer.announcing(door="declaration_converge", target=grant.object, announcements=[told]) as filing:
            await fga_writes.delete_tuples(client, [grant.client_tuple], actor=DECLARATION.subject, origin="declaration")  # noqa: TID251
            await filing.send(told)
        await self._forget(grant)
        self.tick.grants_revoked += 1

    async def _forget(self, grant: GrantTuple) -> None:
        async with self._database.writing() as session:
            await declaration.forget_grant(session, grant, source=declaration.CONVERGE)


async def _held(client: OpenFgaClient, obj: str) -> set[tuple[str, str]]:
    """Each ``(user, relation)`` the store holds on ``obj``."""
    return {(held.user, held.relation) for held in await fga_reads.read_object_tuples(client, obj)}


def _order(grant: GrantTuple) -> tuple[str, str, str]:
    return grant.object, grant.relation, grant.user


async def tick(ctx: Tick) -> ConvergeTick:
    """Converge the estate's own grants onto the mounted declaration; a deployment that mounts none converges nothing."""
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
    converger = _Converger(settings, client=client, database=database, announcer=announcer)
    converged = await converger.run(declared)
    if converged.released or converged.grants_written or converged.grants_revoked or converged.failed:
        log.info("declaration_converged", extra=converged.model_dump())
    return converged
