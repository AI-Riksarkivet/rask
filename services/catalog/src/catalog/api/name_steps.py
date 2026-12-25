"""Finishes or undoes each create, register, rename and deregister of a table whose request stopped partway.

The request records its step on the table's row before it changes `__manifest`, and clears it after. Once the lease has
passed, the catalog's timer takes over a step left there in one conditional write, so nothing the request still writes on
the row lands, and settles it by what `__manifest` shows now. Only a retried create may take its step back; the timer then
leaves the row alone.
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

from catalog.api.authz import object_grants
from catalog.api.dependencies import Resolver, app_wire, get_fga_client, namespace_for_table, require_active_warehouse
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import Settings
from catalog.core.table_objects import RESERVED_MARKER, delete_table_object, holds_a_version
from catalog.services import object_endings, table_claims, table_rows
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import registering
from catalog.services.tables.rename import RenameDetail
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import base_registry, data_directories
from lakehouse.records.table_rows import TableRow, claimed_path


log = logging.getLogger(__name__)

#: How many owed name steps one tick settles; the rest wait one period.
BATCH_LIMIT: Final = 200
#: Who the audit trail names for a tuple written or revoked here.
ACTOR: Final = "system:catalog"

_meter = metrics.get_meter("lance.catalog")
_settled = _meter.create_counter(
    "catalog.name_steps.settled", unit="{step}", description="Changes of a table's name a request owed and never finished, settled by the catalog."
)
_failed = _meter.create_counter(
    "catalog.name_steps.failed", unit="{step}", description="Owed changes of a table's name a tick could not settle; each stays owed for the next tick."
)


def create_series() -> None:
    """Export the failures of every step at 0, or an alert on the rate would miss the first one."""
    for step in table_rows.NAME_STEPS:
        _failed.add(0, {"lance.catalog.step": step})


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
    """Settle up to `BATCH_LIMIT` steps owed for longer than `lease`; one that fails stays owed, behind the others."""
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
    """Take the step `row` owes for a new lease; `None` where somebody settled or took it since the read."""
    async with database.writing() as session:
        return await table_rows.take_over(session, row, older_than=lease, by=f"{ACTOR}:{uuid.uuid4()}")


async def _postpone(database: Database, row: TableRow, *, lease: timedelta) -> None:
    """Leave the step to the next tick, or, where the database does not answer, until this tick's lease has passed."""
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await table_rows.postpone(session, row, older_than=lease)


async def _settle(settling: _Settling, row: TableRow) -> bool:
    """Settle the step `row` owes, and say whether it was still owed at the end.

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
    """Whether `__manifest` now gives the name `segments` to the location `row` holds. In a missing bucket it gives none."""
    resolver = Resolver(settling.request, settling.settings)
    try:
        resolved = await resolver.unless_bucket_missing(segments, resolver.table_now(segments), absent=ResolvedTable(segments=segments))
    except TableNotFoundError, NamespaceNotFoundError:
        return False
    return resolved.location is not None and claimed_path(resolved.location) == row.path


async def _settle_a_claim(settling: _Settling, owed: table_claims.Marked) -> bool:
    """Complete a create or a register whose name reached `__manifest`, and undo any other.

    A create that committed a version is completed even where its namespace is gone: undoing it deletes its rows, which its
    caller may have been told are saved. Any other create, and a register, are undone where the namespace is gone or
    replaced. A create its request had withdrawn and a register whose dataset was never recorded as admitted are always
    undone. Undoing a register deletes nothing at its location, which is not the catalog's.

    Raises:
        ConcurrentModificationError: Something above a table with no committed version, or above a register, is being
            dropped. The step is settled once that is over.
        OSError: The store did not say whether the create committed a version.
    """
    row = owed.row
    location = key_uri(store_of(settling.settings.root), row.path)
    so = settling.settings.storage_options()
    resolves = await _resolves_here(settling, row.segments, row)
    kept = not await _withdrawn(settling.database, owed) if owed.step == "create" else await _admitted(settling.database, owed)
    if resolves and kept:
        committed = owed.step == "create" and await run_in_threadpool(holds_a_version, location, so)
        if committed or await _namespace_admits(settling, row.segments, parents=await _parents_of(settling, row)):
            return await run_in_threadpool(table_claims.settle, settling.database, owed)
    if resolves:
        ns = await namespace_for_table(settling.request, settling.settings, row.segments)
        undo = ("drop_table", DropTableRequest(id=row.segments)) if owed.step == "create" else ("deregister_table", DeregisterTableRequest(id=row.segments))
        with suppress(TableNotFoundError):
            await run_in_threadpool(native.call, ns, *undo)
    if owed.step == "create" and row.catalog_laid_out:
        # The catalog chose the directory, so the marker in it is the catalog's.
        await run_in_threadpool(delete_table_object, location, so, RESERVED_MARKER)
    if owed.step == "create":
        # While the base record still names them. A register's data directories are its registrar's.
        delete = partial(data_directories.delete_table_directories, settling.database, location, uuid=row.uuid, storage_options=so)
        await run_in_threadpool(delete)
    # A create leaves such a record too, where its first write claimed bases and its own undo failed.
    await run_in_threadpool(partial(base_registry.forget_base_record, settling.database, location, uuid=row.uuid, storage_options=so))
    if settling.client is not None:
        await fga_writes.revoke_object_tuples(settling.client, fga_ids.table_object(row.uuid), actor=ACTOR, origin="create")  # noqa: TID251
    ended = await run_in_threadpool(table_claims.end, settling.database, owed)
    if ended:
        await object_endings.end_what_it_keeps(settling.database, "table", uuid=row.uuid)
    return ended


async def _withdrawn(database: Database, owed: table_claims.Marked) -> bool:
    """Whether the create's own request withdrew it, after its first write failed."""
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    return bool(detail and detail.get(table_rows.WITHDRAWING))


async def _admitted(database: Database, owed: table_claims.Marked) -> bool:
    """Whether the register's request recorded that its dataset was admitted."""
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    return bool(detail and detail.get(registering.ADMITTED))


async def _settle_a_rename(settling: _Settling, owed: table_claims.Marked) -> bool:
    """Finish a rename whose new name reached `__manifest`, and withdraw one whose old name still stands.

    Where neither name does, the table is registered under the new one, or under the old one if another table took the
    new one since or its namespace is gone. A new name whose namespace is no longer the one the rename was for is undone.

    A table whose warehouse was deleted while it had neither name is ended as that delete ends a table. The delete listed
    it nowhere.

    Raises:
        ConcurrentModificationError: Something above the new name is being dropped. The step is settled once that is over.
        TableAlreadyExistsError: Other tables have taken both names. Every tick fails on the step until an operator frees
            one of them.
        NamespaceNotFoundError: The new name cannot be taken and the old one's namespace is gone. Every tick fails on the
            step until the namespace is made again.
    """
    row = owed.row
    if await require_active_warehouse(settling.request, settling.settings, row.segments[0]) is None:
        return await _settle_a_deregister(settling, owed)
    detail = await _detail_of(settling.database, owed)
    if detail.undoing:
        return await _undo(settling, owed, detail)
    destination = detail.destination
    if not await _resolves_here(settling, destination, row):
        if await _resolves_here(settling, row.segments, row):
            return await _withdraw(settling, owed, detail)
        ns = await namespace_for_table(settling.request, settling.settings, destination)
        try:
            await run_in_threadpool(_register, ns, destination, detail.location)
        except TableAlreadyExistsError, NamespaceNotFoundError:
            try:
                await run_in_threadpool(_register, ns, row.segments, detail.location)
            except TableAlreadyExistsError, NamespaceNotFoundError:
                log.error("name_step_rename_without_a_name", extra={"uuid": row.uuid, "source": row.name, "destination": CATALOG_DELIMITER.join(destination)})
                raise
            return await _withdraw(settling, owed, detail)
    if await _namespace_admits(settling, destination, parents=None if detail.entered is None else [detail.entered]):
        return await _finish(settling, owed, detail)
    return await _undo(settling, owed, detail)


async def _namespace_admits(settling: _Settling, segments: list[str], *, parents: list[str] | None) -> bool:
    """Whether a table may keep the name `segments`: its namespace stands, and is what the table was to inherit from.

    The request can have stopped before it looked for a drop of that namespace, and the drop before it saw the name.
    `parents` is `None` when nothing says what the table was to inherit from.

    Raises:
        ConcurrentModificationError: Something above the name is being dropped.
    """
    resolver = Resolver(settling.request, settling.settings)
    await object_grants.require_no_drop_above(resolver, resource="table", segments=segments, left_owed=True)
    standing = await resolver.namespace_uuid_now(segments[:-1])
    return standing is not None and (parents is None or fga_ids.namespace_object(standing) in parents)


async def _parents_of(settling: _Settling, row: TableRow) -> list[str] | None:
    """What the table inherits from in OpenFGA, or `None` when OpenFGA holds no `parent` edge of it or is switched off.

    A missing edge does not show that the table belongs to another namespace.
    """
    if settling.client is None:
        return None
    held = await fga_reads.read_object_tuples(settling.client, fga_ids.table_object(row.uuid))
    return [each.user for each in held if each.relation == "parent"] or None


async def _undo(settling: _Settling, owed: table_claims.Marked, detail: RenameDetail) -> bool:
    """Withdraw a rename its own request was undoing because the new name was refused.

    Raises:
        TableAlreadyExistsError: Another table has taken the old name. Every tick fails on the step until an operator
            frees it.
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
    """Finish a rename that landed: its parent edges in OpenFGA, then the table's row under the new name.

    Raises:
        ServiceUnavailableError: The table may still inherit from the namespace it left.
    """
    if settling.client is not None and detail.left is not None and detail.entered is not None:
        obj = fga_ids.table_object(owed.row.uuid)
        await object_grants.end_rename_at(settling.client, obj=obj, to=detail.entered, away=detail.left, actor=ACTOR)
        await fga_writes.unname_child(settling.client, obj=obj, parent=detail.left, actor=ACTOR, origin="rename")  # noqa: TID251
        await fga_writes.name_child(settling.client, obj=obj, parent=detail.entered, actor=ACTOR, origin="rename")  # noqa: TID251
    return await run_in_threadpool(partial(table_claims.settle, settling.database, owed, name=CATALOG_DELIMITER.join(detail.destination)))


async def _withdraw(settling: _Settling, owed: table_claims.Marked, detail: RenameDetail) -> bool:
    """Withdraw a rename that did not land: put its parent edges in OpenFGA back, then clear the step.

    Raises:
        ServiceUnavailableError: The table may still inherit from the namespace it was to enter.
    """
    if settling.client is not None and detail.left is not None and detail.entered is not None:
        obj = fga_ids.table_object(owed.row.uuid)
        await object_grants.end_rename_at(settling.client, obj=obj, to=detail.left, away=detail.entered, actor=ACTOR)
        await fga_writes.name_child(settling.client, obj=obj, parent=detail.left, actor=ACTOR, origin="rename")  # noqa: TID251
    return await run_in_threadpool(table_claims.settle, settling.database, owed)


async def _settle_a_deregister(settling: _Settling, owed: table_claims.Marked) -> bool:
    """Complete a deregister. The table's bytes and the record of the bases they refer to stay."""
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
        await object_endings.end_what_it_keeps(settling.database, "table", uuid=row.uuid)
    return ended


async def _detail_of(database: Database, owed: table_claims.Marked) -> RenameDetail:
    """What the rename's request recorded beside its step.

    Raises:
        ValueError: It recorded nothing, which no rename leaves.
    """
    async with database.reading() as session:
        detail = await table_rows.owed_detail(session, table_uuid=owed.row.uuid, step=owed.step, by=owed.by)
    if detail is None:
        raise ValueError(f"the rename owed on table {owed.row.uuid} recorded no destination")
    return RenameDetail.model_validate(detail)
