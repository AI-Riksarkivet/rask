"""The settle of each change of a table's name a request owed on the table's row and never finished (ADR 0230 §12).

A create, a register, a rename and a deregister each owe their step on the table's row before their first ``__manifest``
call and clear it, or end the row, in a second statement after their last, so no transaction is held across a store
call and no other change of the table's name starts while one is owed. A request that stops between the two leaves the
step owed. Past the lease a request can run for, the catalog's timer takes the step over in one conditional write,
which starts the lease again for that tick alone, after which nothing the request writes on the row lands (a retried
create may still take a create step back, and the tick's settle then misses), and settles it on what ``__manifest``
shows, by the row's uuid and path, as the request would have:

- a **create** is completed where the name resolves to the row's location, and otherwise undone: its reservation
  marker deleted, its base record forgotten, the grants written for the table taken back, the row ended with its data
  directories and what the catalog keeps under its uuid. One its request withdrew after a failed first write is undone
  whatever the name resolves to, the name dropped first where it still does;
- a **register** is completed where the request recorded its dataset admitted and the name resolves to the location,
  and otherwise undone as its door undoes one: the name detached where it resolves there, the base record and the clone
  tags its admission took released (nothing is deleted at a registered location, which is its registrar's), the grants
  taken back and the row ended as a create's is;
- a **rename** is finished where the destination resolves to the location, its child edge written; withdrawn where the
  source does, the edges it moved put back; and where neither does, the destination is registered at the location (or,
  taken by another table since, the source again) and settled as one of the two. One its request recorded as undoing
  (the destination refused the name) is withdrawn whatever resolves: the destination detached, the source registered
  again;
- a **deregister** detaches the name where it still resolves to the location, releases the tags the table held as a
  clone, revokes the table's grants, and ends the row with what the catalog keeps under its uuid.

A step it cannot settle (the store or OpenFGA did not answer, the warehouse is deactivated) is logged, counted and left
behind the others for the next tick. It runs on the catalog's own timer, beside the trash's steps
(:mod:`catalog.api.owed_steps`), once a window whatever the replica count.
"""

import logging
import uuid
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Final

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    DeregisterTableRequest,
    DropTableRequest,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceNotFoundError,
    RegisterTableRequest,
    TableAlreadyExistsError,
    TableNotFoundError,
)
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from pydantic import BaseModel

from catalog.api.dependencies import Resolver, app_wire, get_fga_client, namespace_for_table
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import Settings
from catalog.core.table_objects import RESERVED_MARKER, delete_table_object
from catalog.services import object_endings, table_claims, table_rows
from catalog.services.tables import registering
from catalog.services.tables.rename import RenameDetail
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import base_registry
from lakehouse.records.table_rows import TableRow, claimed_path


log = logging.getLogger(__name__)

#: How many owed name steps one tick settles; the rest wait one period.
BATCH_LIMIT: Final = 200
#: Who the trail names as having written or revoked a tuple the timer settles: the catalog acting on its own.
ACTOR: Final = "system:catalog"

_meter = metrics.get_meter("lance.catalog")
_settled = _meter.create_counter(
    "catalog.name_steps.settled", unit="{step}", description="Changes of a table's name a request owed and never finished, settled by the catalog."
)
_failed = _meter.create_counter(
    "catalog.name_steps.failed", unit="{step}", description="Owed changes of a table's name a tick could not settle; each stays owed for the next tick."
)


class NameStepsTick(BaseModel):
    """What one tick did."""

    settled: int = 0
    failed: int = 0


class _Settling(BaseModel):
    """What every step of one tick is settled with."""

    model_config = {"frozen": True, "arbitrary_types_allowed": True}

    request: Request
    settings: Settings
    database: Database
    client: OpenFgaClient | None


async def tick(ctx: Tick, *, lease: timedelta) -> NameStepsTick:
    """Settle every change of a table's name left owed for longer than ``lease``."""
    database = app_wire(ctx.request, "database", Database)
    async with database.reading() as session:
        left = await table_rows.left_owed(session, older_than=lease, limit=BATCH_LIMIT)
    settling = _Settling(request=ctx.request, settings=ctx.settings, database=database, client=await get_fga_client(ctx.request))
    done = NameStepsTick()
    for read in left:
        step = {"lance.catalog.step": read.owed_step or ""}
        row: TableRow | None = None
        try:
            if (row := await _take_over(database, read, lease=lease)) is None:
                continue
            settled = await _settle(settling, row)
        except Exception as exc:  # noqa: BLE001 — one table a tick cannot settle must not stop the others; the next tick tries it again
            log.error(
                "name_step_not_settled", extra={"uuid": read.uuid, "table": read.name, "step": read.owed_step, "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
            _failed.add(1, step)
            done.failed += 1
            if row is not None:
                await _postpone(database, row, lease=lease)
            continue
        if settled:
            log.warning("name_step_settled", extra={"uuid": row.uuid, "table": row.name, "step": row.owed_step})
            _settled.add(1, step)
            done.settled += 1
    return done


async def _take_over(database: Database, row: TableRow, *, lease: timedelta) -> TableRow | None:
    """Take ``row``'s step from whoever left it, under a name of this tick's own and for a lease of its own; ``None``
    where it was settled, acted on again or taken by another tick since the read."""
    async with database.writing() as session:
        return await table_rows.take_over(session, row, older_than=lease, by=f"{ACTOR}:{uuid.uuid4()}")


async def _postpone(database: Database, row: TableRow, *, lease: timedelta) -> None:
    """Hand the step this tick took on ``row`` back for the next tick, behind the others; where the database does not
    answer, it stays this tick's until the lease its takeover began has passed."""
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await table_rows.postpone(session, row, older_than=lease)


async def _settle(settling: _Settling, row: TableRow) -> bool:
    """Settle the step ``row`` owes; whether it was still owed when the settle's last statement ran.

    Raises:
        Exception: A store, OpenFGA or the catalog's database did not answer, or the warehouse is deactivated.
    """
    by = row.owed_by or ""
    match row.owed_step:
        case "create" | "register" as step:
            return await _settle_a_claim(settling, table_claims.Marked(row=row, step=step, by=by))
        case "rename" | "deregister" as step:
            owed = table_claims.Marked(row=row, step=step, by=by)
            return await (_settle_a_rename(settling, owed) if step == "rename" else _settle_a_deregister(settling, owed))
        case _:
            raise ValueError(f"no name step {row.owed_step!r} is settled here")


async def _resolves_here(settling: _Settling, segments: list[str], row: TableRow) -> bool:
    """Whether ``segments`` names, in ``__manifest`` now, the table at the location ``row`` holds."""
    try:
        resolved = await Resolver(settling.request, settling.settings).table_now(segments)
    except TableNotFoundError, NamespaceNotFoundError:
        return False
    return resolved.location is not None and claimed_path(resolved.location) == row.path


async def _settle_a_claim(settling: _Settling, owed: table_claims.Marked) -> bool:
    """A create, completed where its name resolves to the location and its request did not withdraw it; a register,
    completed where it was also admitted; either undone otherwise, a withdrawn create's name dropped as its request
    would have dropped it."""
    row = owed.row
    resolves = await _resolves_here(settling, row.segments, row)
    kept = not await _withdrawn(settling.database, owed) if owed.step == "create" else await _admitted(settling.database, owed)
    if resolves and kept:
        return await run_in_threadpool(table_claims.settle, settling.database, owed)
    location = key_uri(store_of(settling.settings.root), row.path)
    so = settling.settings.storage_options()
    if resolves:
        ns = await namespace_for_table(settling.request, settling.settings, row.segments)
        undo = ("drop_table", DropTableRequest(id=row.segments)) if owed.step == "create" else ("deregister_table", DeregisterTableRequest(id=row.segments))
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, *undo)
    if owed.step == "create" and row.catalog_laid_out:
        # The catalog chose the directory, so the marker in it is the catalog's.
        await run_in_threadpool(delete_table_object, location, so, RESERVED_MARKER)
    # The record's entries, its directories and the tags on what it clones, a create's as a register's: a create whose
    # first write claimed bases and whose rollback the database did not answer leaves its record for this undo.
    await run_in_threadpool(partial(base_registry.forget_base_record, settling.database, location, uuid=row.uuid, storage_options=so))
    if settling.client is not None:
        await fga_writes.revoke_object_tuples(settling.client, fga_ids.table_object(row.uuid), actor=ACTOR, origin="create")  # noqa: TID251
    ended = await run_in_threadpool(table_claims.end, settling.database, owed)
    if ended:
        await object_endings.end_what_it_keeps(settling.settings, settling.database, "table", uuid=row.uuid)
    return ended


async def _withdrawn(database: Database, owed: table_claims.Marked) -> bool:
    """Whether the request that owes the create ``owed`` withdrew it after its first write failed
    (:func:`catalog.services.table_rows.withdraw`)."""
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    return bool(detail and detail.get(table_rows.WITHDRAWING))


async def _admitted(database: Database, owed: table_claims.Marked) -> bool:
    """Whether the registration ``owed`` recorded its dataset admitted (:data:`registering.ADMITTED`)."""
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    return bool(detail and detail.get(registering.ADMITTED))


async def _settle_a_rename(settling: _Settling, owed: table_claims.Marked) -> bool:
    """A rename: finished where its destination resolves to the location, withdrawn where its source does, and otherwise
    the destination registered there (the source, where another table took the destination since). Where other tables
    took both names since, no name is left to register the location under: the step stays owed, each tick failing on it
    (`CatalogNameStepUnsettled`), until an operator frees one.

    Raises:
        TableAlreadyExistsError: Other tables hold both the destination and the source.
    """
    row = owed.row
    detail = RenameDetail.model_validate(await _detail_of(settling.database, owed))
    if detail.undoing:
        return await _undo(settling, owed, detail)
    destination = detail.destination
    if await _resolves_here(settling, destination, row):
        return await _finish(settling, owed, detail)
    if await _resolves_here(settling, row.segments, row):
        return await _withdraw(settling, owed, detail)
    ns = await namespace_for_table(settling.request, settling.settings, destination)
    try:
        await run_in_threadpool(_register, ns, destination, detail.location)
    except TableAlreadyExistsError:
        try:
            await run_in_threadpool(_register, ns, row.segments, detail.location)
        except TableAlreadyExistsError:
            log.error("name_step_rename_without_a_name", extra={"uuid": row.uuid, "source": row.name, "destination": CATALOG_DELIMITER.join(destination)})
            raise
        return await _withdraw(settling, owed, detail)
    return await _finish(settling, owed, detail)


async def _undo(settling: _Settling, owed: table_claims.Marked, detail: RenameDetail) -> bool:
    """Withdraw a rename its request was undoing, the destination having refused the name: the destination detached
    where it still resolves to the location, the source registered there again where it does not, and the edges put
    back. Never finished: the name it was refused under is not one it may keep.

    Raises:
        TableAlreadyExistsError: Another table took the source since; the step stays owed until an operator frees it.
    """
    row = owed.row
    if await _resolves_here(settling, detail.destination, row):
        ns = await namespace_for_table(settling.request, settling.settings, detail.destination)
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=detail.destination))
    if not await _resolves_here(settling, row.segments, row):
        ns = await namespace_for_table(settling.request, settling.settings, row.segments)
        try:
            await run_in_threadpool(_register, ns, row.segments, detail.location)
        except TableAlreadyExistsError:
            log.error(
                "name_step_rename_without_a_name", extra={"uuid": row.uuid, "source": row.name, "destination": CATALOG_DELIMITER.join(detail.destination)}
            )
            raise
    return await _withdraw(settling, owed, detail)


def _register(ns: LanceNamespace, segments: list[str], location: str) -> None:
    native.call(ns, "register_table", RegisterTableRequest(id=segments, location=location))


async def _finish(settling: _Settling, owed: table_claims.Marked, detail: RenameDetail) -> bool:
    """Finish a rename that landed: the edges it moved completed, then the row held under the destination."""
    if settling.client is not None and detail.left is not None and detail.entered is not None:
        obj = fga_ids.table_object(owed.row.uuid)
        await fga_writes.move_parent(settling.client, obj=obj, source=detail.left, destination=detail.entered, actor=ACTOR, origin="rename")  # noqa: TID251
        await fga_writes.unname_child(settling.client, obj=obj, parent=detail.left, actor=ACTOR, origin="rename")  # noqa: TID251
        await fga_writes.name_child(settling.client, obj=obj, parent=detail.entered, actor=ACTOR, origin="rename")  # noqa: TID251
    return await run_in_threadpool(partial(table_claims.settle, settling.database, owed, name=CATALOG_DELIMITER.join(detail.destination)))


async def _withdraw(settling: _Settling, owed: table_claims.Marked, detail: RenameDetail) -> bool:
    """Withdraw a rename that did not land: the edges it moved put back, then its step cleared."""
    if settling.client is not None and detail.left is not None and detail.entered is not None:
        obj = fga_ids.table_object(owed.row.uuid)
        await fga_writes.move_parent(settling.client, obj=obj, source=detail.entered, destination=detail.left, actor=ACTOR, origin="rename")  # noqa: TID251
        await fga_writes.name_child(settling.client, obj=obj, parent=detail.left, actor=ACTOR, origin="rename")  # noqa: TID251
    return await run_in_threadpool(table_claims.settle, settling.database, owed)


async def _settle_a_deregister(settling: _Settling, owed: table_claims.Marked) -> bool:
    """A deregister: the name detached where it still resolves to the location, the table's tags on what it clones
    released, its grants revoked, and the row ended with what was kept for it under its uuid, as the door ends them; the
    bytes and their base record stay, as the door leaves them."""
    row = owed.row
    if await _resolves_here(settling, row.segments, row):
        ns = await namespace_for_table(settling.request, settling.settings, row.segments)
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=row.segments))
    location = key_uri(store_of(settling.settings.root), row.path)
    so = settling.settings.storage_options()
    await run_in_threadpool(partial(base_registry.release_clone_sources, settling.database, location, uuid=row.uuid, storage_options=so))
    if settling.client is not None:
        await fga_writes.revoke_object_tuples(settling.client, fga_ids.table_object(row.uuid), actor=ACTOR, origin="lifecycle_delete")  # noqa: TID251
    ended = await run_in_threadpool(table_claims.end, settling.database, owed)
    if ended:
        await object_endings.end_what_it_keeps(settling.settings, settling.database, "table", uuid=row.uuid)
    return ended


async def _detail_of(database: Database, owed: table_claims.Marked) -> dict[str, object]:
    """What the request that owes ``owed`` recorded beside its step.

    Raises:
        ValueError: The step recorded nothing, which no door that owes a rename leaves.
    """
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    if detail is None:
        raise ValueError(f"the rename owed on table {owed.row.uuid} recorded no destination")
    return detail
