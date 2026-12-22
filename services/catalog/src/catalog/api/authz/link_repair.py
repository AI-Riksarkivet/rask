"""Writes back the link between a table or namespace and its container where OpenFGA lost it.

The link is the `parent` tuple of the object and the `child` tuple of its container. It follows from the object's name, so
the catalog can write it without a decision by anybody; it never writes a grant. An object whose `parent` tuple names
another container is left alone, since a second one would let the readers of two containers in.

What maintenance asks for is out of date by the time it arrives, so each object is judged again with its row locked, and
the tuples are read and written before the lock goes. The lock is enough because every request that moves or ends an object
writes its row, and after that reads, or reads again, the tuples it moves or revokes. It therefore either came first, and
the row says so, or it waits here for the row and then finds the tuples written:

- A create, declare or register owes its step on the table's row until the tuples are written or, when it is undone, until
  the row goes. A table that owes a step is refused.
- A rename owes its step before it moves the `parent` tuple and until it wrote the `child` tuple on the destination. The
  row's revision tells a finished rename from none.
- A drop, a cascade, a deregister and a warehouse's delete mark a table before they take its name away, and revoke its
  tuples afterwards. An undrop moves the revision too. While a table's row is unchanged its namespace also stands: a drop
  of the namespace alone is refused, and a cascade marks the table first.
- The catalog's timer acts only on a row that owes a step.

A namespace is never renamed and may have no row to lock, so it is claimed first, as the ghosts' repair does
(`namespace_judgements`). The claim is committed by itself: a delete that finds no row waits for nobody.

- A drop into the trash, an undrop and another repair are refused by the claim, or refuse it.
- A final drop, its cascade and a warehouse's delete (`object_grants.end_removed_subtree`) take a namespace out of its
  index, delete the `child` tuple of the topmost one, then delete each one's row, and then read its tuples again and revoke
  them. They delete a row whatever it holds, so the namespace is looked up in its index once its row is locked, and is
  refused when it has left. A repair that found it there may write the `child` tuple back after it was deleted. It still
  holds the row then, so the delete of the row waits for it, and the read that follows finds both tuples.
- The fence of a drop is kept off as well (`namespace_fences.keep_out_drops`), on the namespace and all above it. A
  warehouse's delete raises none, and the lookup and the row alone decide against it.
- A create writes its `child` tuple last, once the index names the namespace. The repair may write the same one before it.
  A create that is undone raises the fence, takes the namespace out of its index, and then revokes.
"""

import uuid as uuids
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict, Field, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import wired
from catalog.api.dependencies import Resolver, warehouse_object
from catalog.services import grant_reconcile, manifest_reclaim, namespace_fences, namespace_judgements, row_locks, table_rows
from catalog.services.object_uuids import UnidentifiedObjectError
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit.lance_session import fresh_session
from lakehouse.maintenance_doors import LinkRebuildResponse
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import namespace_index
from lakehouse.records import table_rows as standing_tables
from lakehouse.records.table_rows import TableRow


__all__ = ["rebuild_links"]

_CHANGED: Final = "it changed while the repair judged it; the next audit judges it again"
_NO_CONTAINER: Final = "no container has the name that its own name begins with"


class _RefusedError(Exception):
    """The object is left alone, for the reason given."""


class _LinkRepair(BaseModel):
    """One request's repair, and what it did so far."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: SkipValidation[OpenFgaClient]
    context: AuthzContext
    resolver: Resolver
    database: Database
    #: The request, which holds the claims on the namespaces it judges.
    by: str = Field(default_factory=lambda: uuids.uuid7().hex)
    answer: LinkRebuildResponse = Field(default_factory=LinkRebuildResponse)

    @asynccontextmanager
    async def judging(self, obj: str) -> AsyncGenerator[None]:
        """Run the block for one object, and answer the object as refused when it is not to be linked."""
        try:
            yield
        except (_RefusedError, ConcurrentModificationError, UnidentifiedObjectError) as exc:
            self.answer.refused[obj] = str(exc)

    async def tables(self, objects: Sequence[str]) -> None:
        async with self.database.reading() as session:
            rows = await standing_tables.of_uuids(session, [obj.partition(":")[2] for obj in objects])
        for obj in objects:
            async with self.judging(obj):
                await self._table(obj, rows.get(obj.partition(":")[2]))

    async def _table(self, obj: str, row: TableRow | None) -> None:
        if row is None:
            raise _RefusedError("no table has this uuid")
        if row.owed_step is not None or row.dropped:
            raise _RefusedError(grant_reconcile.row_refusal(row))
        # Read before the transaction opens, since both take a connection of their own.
        if (await self.resolver.table_now(row.segments)).uuid != row.uuid:
            raise _RefusedError(f"the name {row.name!r} does not resolve to it")
        if (container := await self.resolver.namespace_uuid_now(row.segments[:-1])) is None:
            raise _RefusedError(_NO_CONTAINER)
        async with self.database.writing() as session, row_locks.waiting_at_most(session, what=f"table {row.name}"):
            if not await table_rows.hold_as_read(session, row):
                raise _RefusedError(_CHANGED)
            await self._write_what_is_missing(obj, name=row.name, container=fga_ids.namespace_object(container))

    async def namespaces(self, objects: Sequence[str]) -> None:
        settings = self.context.settings
        roots = await manifest_reclaim.roots(self.database, settings)
        try:
            recorded = await run_in_threadpool(partial(namespace_index.recorded_namespaces, roots, settings.storage_options(), session=fresh_session()))
        except (OSError, ValueError, RuntimeError) as exc:
            unread = f"the namespaces the indexes record could not be read whole: {type(exc).__name__}: {exc}"
            self.answer.refused |= dict.fromkeys(objects, unread)
            return
        names = {obj: name for obj in objects if (name := recorded.by_uuid.get(obj.partition(":")[2])) is not None}
        self.answer.refused |= {obj: "no index records this namespace" for obj in objects if obj not in names}
        by_name = {name: uuid for uuid, name in recorded.by_uuid.items()}
        try:
            async with self.database.writing() as session:
                claimed = await namespace_judgements.claim(session, [obj.partition(":")[2] for obj in names], by=self.by)
            for obj, name in names.items():
                async with self.judging(obj):
                    await self._namespace(obj, name=name, by_name=by_name, kept=claimed.kept.get(obj.partition(":")[2]))
        finally:
            await grant_reconcile.withdraw_claims(self.database, by=self.by)

    async def _namespace(self, obj: str, *, name: str, by_name: dict[str, str], kept: str | None) -> None:
        """Link one namespace. `kept` is why the request's claim did not land on it."""
        if kept is not None:
            raise _RefusedError(kept)
        segments, uuid = name.split(CATALOG_DELIMITER), obj.partition(":")[2]
        if len(segments) == 1:
            raise _RefusedError("it is a warehouse's own entry in its index, and the warehouse holds its grants")
        # The names above come from the index as it was read. They still hold where the namespace itself does, since none of
        # them can end while it stands.
        above = [by_name.get(CATALOG_DELIMITER.join(segments[:depth])) for depth in range(2, len(segments))]
        # Also resolves the warehouse for the request, so that the lookup below opens no second transaction.
        if await self.resolver.warehouse_root(segments[0]) is None or None in above:
            raise _RefusedError(_NO_CONTAINER)
        fenced = [uuid, *(each for each in above if each is not None)]
        container = fga_ids.namespace_object(fenced[-1]) if above else warehouse_object(self.context.settings, segments[0])
        if container is None:
            raise _RefusedError(_NO_CONTAINER)
        async with self.database.writing() as session, row_locks.waiting_at_most(session, what=f"namespace {name}"):
            await self._hold_namespace(session, uuid, fenced=fenced, segments=segments)
            await self._write_what_is_missing(obj, name=name, container=container)

    async def _hold_namespace(self, session: AsyncSession, uuid: str, *, fenced: list[str], segments: list[str]) -> None:
        """Keep every request that could end the namespace waiting until `session` ends, and refuse if one came first."""
        await namespace_fences.keep_out_drops(session, fenced, resource="namespace", segments=segments)
        if not await namespace_judgements.hold_claimed(session, uuid, by=self.by):
            raise _RefusedError(_CHANGED)
        if await self.resolver.namespace_uuid_now(segments) != uuid:
            raise _RefusedError(_CHANGED)

    async def _write_what_is_missing(self, obj: str, *, name: str, container: str) -> None:
        """Write the tuples of the link that OpenFGA lacks. The caller holds the object's row."""
        parents = {held.user for held in await fga_reads.read_object_tuples(self.client, obj) if held.relation == "parent"}
        if elsewhere := sorted(parents - {container}):
            raise _RefusedError(f"its `parent` tuple names {', '.join(elsewhere)}, and its name {name!r} says {container}: which is right is a person's to say")
        actor = caller_subject(self.context.token)
        written = await fga_writes.restore_link(self.client, obj=obj, parent=container, actor=actor, origin="link_repair")  # noqa: TID251
        if not written:
            raise _RefusedError(f"its link to {container} stands")
        self.answer.written[obj] = [f"{edge.user} {edge.relation} {edge.object}" for edge in written]


async def rebuild_links(context: AuthzContext, objects: Sequence[str], *, resolver: Resolver, database: Database) -> LinkRebuildResponse:
    """Write the missing tuples of the link between each of `objects` and its container, and say why the others are left.

    Raises:
        ServiceUnavailableError: OpenFGA is on but not connected, or it or the catalog's database did not answer. The links
            written before that stand.
    """
    if (client := wired(context.settings, context.client)) is None:
        return LinkRebuildResponse(refused=dict.fromkeys(objects, "authorization is off in the catalog"))
    repair = _LinkRepair(client=client, context=context, resolver=resolver, database=database)
    asked = list(dict.fromkeys(objects))
    minted = [obj for obj in asked if obj.startswith(("table:", "namespace:")) and grant_reconcile.minted_uuid(obj) is not None]
    repair.answer.refused = {obj: "it is not a table or namespace by a uuid as the catalog spells it" for obj in asked if obj not in minted}
    if tables := [obj for obj in minted if obj.startswith("table:")]:
        await repair.tables(tables)
    if namespaces := [obj for obj in minted if obj.startswith("namespace:")]:
        await repair.namespaces(namespaces)
    return repair.answer
