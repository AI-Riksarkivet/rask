"""Brings the grants on the estate's own objects in line with the declaration file rendered from git.

The file names the estate's administrators and the roles the release's services hold. Each tick grants what it asks for
and revokes what git stopped declaring. The catalog does this itself (ADR 0235), because the rask operator, which declares
the tenants, must not be able to grant itself the role it does so with.

A tick may be repeated, or overlap another. A grant that fails is left to the next one.
"""

import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Literal, get_args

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

#: The kinds of work of a tick, which the failure counter is labelled by. The object a failure is about is in the log only.
type Step = Literal["read_declaration", "release", "read_grants", "grant", "revoke", "revoke_own_roles", "revoke_declaring_role"]

_failed = metrics.get_meter("lance.catalog").create_counter(
    "catalog.declaration_converge.failed",
    unit="{step}",
    description="Steps of converging the mounted estate declaration a tick could not finish, by step; the next tick tries again.",
)


def create_series() -> None:
    """Export the failures of every step at 0, or an alert on the rate would miss the first one."""
    for step in get_args(Step.__value__):
        _count_failed(step, 0)


def _count_failed(step: Step, failures: int = 1) -> None:
    _failed.add(failures, {"lance.catalog.step": step})


class ConvergeTick(BaseModel):
    """What one tick did."""

    skipped: bool = False
    #: Each project, warehouse and role no longer marked as git's, because the file names no declaring identity.
    released: list[str] = Field(default_factory=list)
    grants_written: int = 0
    grants_revoked: int = 0
    #: What could not be converged this tick.
    failed: list[str] = Field(default_factory=list)


class _Converger:
    """One tick's work, and the `ConvergeTick` it fills in."""

    def __init__(self, settings: Settings, *, client: OpenFgaClient | None, database: Database, announcer: Announcer) -> None:
        self._settings = settings
        self._client = decisions.wired(settings, client)
        self._database = database
        self._announcer = announcer
        self.tick = ConvergeTick()

    async def run(self, declared: Declaration) -> ConvergeTick:
        """Release what git no longer manages, then write and revoke grants."""
        await self._attempt("release", partial(self._release, declared))
        await self._attempt("read_grants", partial(self._grants, declared))
        return self.tick

    async def _attempt(self, step: Step, work: Callable[[], Awaitable[None]], *, on: str | None = None) -> bool:
        """Run `work`, and say whether it ran to its end; `on` names what it is about."""
        try:
            await work()
        except Exception:
            # One object's failure must not keep the others from this tick.
            what = step if on is None else f"{step}:{on}"
            log.warning("declaration_converge_failed", extra={"object": what}, exc_info=True)
            _count_failed(step)
            self.tick.failed.append(what)
            return False
        return True

    async def _release(self, declared: Declaration) -> None:
        """Unmark every project, warehouse and role that is git's, while the file names no declaring identity.

        Only that identity could release what it marked. The data and the grants stay, and anybody with the right may then
        change them through the API. All of it is one transaction, so no role stays git's in a project that is not.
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
        """Write each declared grant OpenFGA lacks, and revoke each one written here that git no longer declares.

        A declared grant that already stands is not recorded: somebody made it through the API, and it stays when git
        stops declaring it. Nothing is revoked on an object where a grant failed this tick, so that replacing the estate's
        administrator never leaves it with none.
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
            if not await self._attempt("grant", partial(self._grant, self._client, grant), on=f"{grant.object}#{grant.relation}"):
                ungranted.add(grant.object)
        for grant in sorted(recorded - wanted, key=_order):
            if grant.object in ungranted:
                continue
            await self._attempt("revoke", partial(self._revoke, self._client, grant), on=f"{grant.object}#{grant.relation}")
        for obj in self._estate_objects:
            await self._attempt("revoke_own_roles", partial(self._revoke_undeclared_own_roles, self._client, obj, wanted), on=obj)
        root = self._settings.fga_root_object
        if root not in ungranted:
            await self._attempt("revoke_declaring_role", partial(self._revoke_undeclared_declaring_role, self._client, wanted), on=root)

    @property
    def _estate_objects(self) -> tuple[str, str]:
        """The estate root and the estate's own warehouse, the only objects the declaration grants on."""
        return self._settings.fga_root_object, self._settings.fga_default_warehouse_object

    def _wanted(self, declared: Declaration) -> set[GrantTuple]:
        """What the declaration asks for, and the maintenance rung on the estate's own warehouse.

        Other warehouses get that rung when they are created and at start-up. The estate's own is never created through
        the API.
        """
        root, estate_warehouse = self._estate_objects
        maintainers = {
            GrantTuple(user=t.user, relation=t.relation, object=t.object) for t in warehouse_grants.maintainer_tuples(self._settings, estate_warehouse)
        }
        return declared.tuples(root=root, estate_warehouse=estate_warehouse) | maintainers

    async def _revoke_undeclared_own_roles(self, client: OpenFgaClient, obj: str, wanted: set[GrantTuple]) -> None:
        """Take from the release's own accounts (`LANCE_OWN_ACCOUNTS`) each machine role on `obj` git does not declare.

        It goes whether or not a tick wrote it. A role held by any other principal was granted through the API and stays.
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
        """Take the declaring role on the estate root from every holder git does not name, a user or a userset.

        No endpoint grants this role, so whoever else holds it got it past the catalog.
        """
        root = self._settings.fga_root_object
        kept = {grant.user for grant in wanted if (grant.relation, grant.object) == (declaration.DECLARING_ROLE, root)}
        held = await fga_reads.read_all_tuples(client, obj=root, relation=declaration.DECLARING_ROLE)
        for stray in sorted({found.user for found in held} - kept):
            await self._revoke(client, GrantTuple(user=stray, relation=declaration.DECLARING_ROLE, object=root))

    async def _grant(self, client: OpenFgaClient, grant: GrantTuple) -> None:
        # Read again: a grant somebody made since the tick's first read is theirs, and recording it would have a later
        # tick revoke it. One made between this read and the record below is still taken for git's.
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
    """Each user and relation OpenFGA holds on `obj`."""
    return {(held.user, held.relation) for held in await fga_reads.read_object_tuples(client, obj)}


def _order(grant: GrantTuple) -> tuple[str, str, str]:
    return grant.object, grant.relation, grant.user


async def tick(ctx: Tick) -> ConvergeTick:
    """Converge the estate's own grants; with no declaration file, or one that cannot be read, nothing changes."""
    request, settings = ctx.request, ctx.settings
    if not settings.declaration_file:
        return ConvergeTick(skipped=True)
    try:
        declared = await run_in_threadpool(declaration.load, settings.declaration_file)
    except declaration.DeclarationUnreadableError:
        log.exception("declaration_unreadable", extra={"path": settings.declaration_file})
        _count_failed("read_declaration")
        return ConvergeTick(failed=["read_declaration"])
    client = await get_fga_client(request)
    database = await get_database(request)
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
