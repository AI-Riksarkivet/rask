"""The tick that settles each step a request claimed on a trashed object, or on a table's name, and never finished
(ADR 0230 §1, §10, §12).

A drop, an undrop and a release each claim the object's row in one statement, take their step outside the database (a
row of ``__manifest``, OpenFGA's tuples) and confirm in a second statement, so no transaction is held across a store
call. A request that stops between the two leaves the row owed a step, and while it is owed no other request acts on the
object. Past the lease a request can run for, this tick settles it on what the store shows:

- a **drop** is completed, never undone: its mark was the drop's commit, and its event was owed in the same
  transaction. A table still registered under the uuid is detached, then the mark is confirmed; a destroyed table whose
  location holds no byte is ended there, since no purge takes a place holding none. A namespace still standing under the uuid is dropped, each table no
  uuid identifies in it detached and announced first, as its cascade detaches and announces it after the mark. One still holding only objects whose own drops
  are owed waits for them; one holding anything else (a table created in it while its cascade ran) cannot be dropped
  by anyone, so its drop is withdrawn and announced as an undrop, its tables staying in the trash for theirs;
- an **undrop** is finished where the object resolves to its uuid again, its row a live object's, and withdrawn where it does
  not, the object staying in the trash as it was;
- a **release** is withdrawn: the grants it revoked stay revoked, and the next release revokes the rest and stamps it.

A create, a register, a rename or a deregister a request left owed on a table's row is settled in the same tick
(:mod:`catalog.api.name_steps`), a warehouse create's hold its create left is withdrawn, and so is the drift repair's
claim on a namespace's row its request left (``namespace_judgements.withdraw_lapsed``), which ends nothing. It runs on the catalog's
own timer (`catalog.api.timers`), once a window whatever the replica count.
"""

import logging
from contextlib import suppress
from datetime import timedelta
from typing import Final

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    DeregisterTableRequest,
    DropNamespaceRequest,
    LanceNamespace,
    LanceNamespaceError,
    NamespaceNotEmptyError,
    NamespaceNotFoundError,
    TableNotFoundError,
)
from opentelemetry import metrics
from pydantic import BaseModel

from catalog.api import name_steps
from catalog.api.announcing import get_announcer
from catalog.api.authz import objects
from catalog.api.dependencies import Resolver, app_wire, get_fga_client, namespace_for_table
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier
from catalog.services import namespace_judgements, object_endings, request_lease, trashing, warehouses
from catalog.services.announcement_intents import unidentified_table_deregistered
from catalog.services.namespace_subtrees import collect_descendants, detach_unidentified_table
from catalog.services.object_uuids import UnidentifiedObjectError
from catalog.services.tables import destroy
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.records import table_rows
from lakehouse.records.trash import TrashRecord


log = logging.getLogger(__name__)

#: How long a claimed step is its request's own, which a request outlasts only by stopping.
LEASE: Final[timedelta] = request_lease.LEASE
#: What stands in for the uuid of a table that has none.
_UNIDENTIFIED: Final = ""
#: How many owed steps one tick settles; the rest wait one period.
BATCH_LIMIT: Final = 200

_meter = metrics.get_meter("lance.catalog")
_settled = _meter.create_counter(
    "catalog.owed_steps.settled",
    unit="{step}",
    description="Steps a request claimed on a trashed object or a table's name and never finished, and warehouse creates' holds (step"
    " warehouse_claim) and the drift repair's namespace claims (step judge) kept past the lease, settled by the catalog.",
)
_failed = _meter.create_counter(
    "catalog.owed_steps.failed",
    unit="{step}",
    description="Owed steps, withdrawals of lapsed warehouse create holds (step warehouse_claim) and drift repair claims (step judge) among them,"
    " a tick could not settle; each stays owed for the next tick.",
)


class OwedStepsTick(BaseModel):
    """What one tick did: the trash's steps, the owed changes of a table's name, the lapsed warehouse create holds
    withdrawn (step ``warehouse_claim``) and the lapsed drift repair claims withdrawn (step ``judge``), counted together."""

    settled: int = 0
    failed: int = 0


async def tick(ctx: Tick) -> OwedStepsTick:
    """Settle every step left owed for longer than :data:`LEASE`."""
    database = app_wire(ctx.request, "database", Database)
    # First, and on its own guard: a read the steps below make raises out of the tick, and a lapsed claim left by it
    # would keep its project undeletable for as long as that read fails.
    claims = await _withdraw_lapsed_claims(database)
    judgements = await _withdraw_lapsed_judgements(database)
    async with database.reading() as session:
        left = await trashing.left_owed(session, older_than=LEASE, limit=BATCH_LIMIT)
    done = OwedStepsTick()
    for record in left:
        step = {"lance.catalog.step": record.owed_step or ""}
        try:
            try:
                restored = await _take_the_step(ctx, record, database=database)
            except NamespaceNotEmptyError:
                settled = await _withdrawn_or_waiting(ctx, database, record)
            else:
                settled = await _settle_on_the_row(ctx.settings, database, record, restored=restored)
        except Exception as exc:  # noqa: BLE001 — one object a tick cannot settle must not stop the others; the next tick tries it again
            log.error("owed_step_not_settled", extra={"uuid": record.uuid, "step": record.owed_step, "error": f"{type(exc).__name__}: {exc}"[:300]})
            _failed.add(1, step)
            done.failed += 1
            await _kept_for_the_next_tick(database, record)
            continue
        if settled:
            log.warning("owed_step_settled", extra={"uuid": record.uuid, "kind": record.kind, "step": record.owed_step})
            _settled.add(1, step)
            done.settled += 1
    names = await name_steps.tick(ctx, lease=LEASE)
    return OwedStepsTick(
        settled=done.settled + names.settled + claims.settled + judgements.settled, failed=done.failed + names.failed + claims.failed + judgements.failed
    )


async def _withdraw_lapsed_claims(database: Database) -> OwedStepsTick:
    """Withdraw each warehouse create's hold its create has kept past :data:`LEASE`: a create that stopped after taking
    it (its pod ended, or it was cancelled before its own withdrawal ran) leaves a claim holding the id and the bucket for
    nothing, and its project undeletable, or a warehouse's row its delete cannot mark. The bucket is not touched: a bucket
    the create made stays, marked or not, and the next create of the warehouse judges it by its mark."""
    step = {"lance.catalog.step": "warehouse_claim"}
    try:
        async with database.writing() as session:
            withdrawn = await warehouses.withdraw_lapsed(session, limit=BATCH_LIMIT)
    except Exception as exc:  # noqa: BLE001 — the tick's other steps run whatever this one meets; the next tick tries it again
        log.error("owed_step_not_settled", extra={"step": "warehouse_claim", "error": f"{type(exc).__name__}: {exc}"[:300]})
        _failed.add(1, step)
        return OwedStepsTick(failed=1)
    for warehouse_id in withdrawn:
        log.warning("owed_step_settled", extra={"warehouse": warehouse_id, "kind": "warehouse", "step": "warehouse_claim"})
    if withdrawn:
        _settled.add(len(withdrawn), step)
    return OwedStepsTick(settled=len(withdrawn))


async def _withdraw_lapsed_judgements(database: Database) -> OwedStepsTick:
    """Withdraw each claim the drift repair's ghost door has held on a namespace's row past :data:`LEASE`, exactly as its
    request would (``namespace_judgements.withdraw_lapsed``): a request that stopped after its claim committed leaves the
    namespace's drop and label doors answering 409 until it is withdrawn. It ends nothing: the request acts on its claims
    only within ``namespace_judgements.HELD``, short of the lease."""
    step = {"lance.catalog.step": namespace_judgements.STEP}
    try:
        async with database.writing() as session:
            withdrawn = await namespace_judgements.withdraw_lapsed(session, limit=BATCH_LIMIT)
    except Exception as exc:  # noqa: BLE001 — the tick's other steps run whatever this one meets; the next tick tries it again
        log.error("owed_step_not_settled", extra={"step": namespace_judgements.STEP, "error": f"{type(exc).__name__}: {exc}"[:300]})
        _failed.add(1, step)
        return OwedStepsTick(failed=1)
    for namespace_uuid in sorted(withdrawn):
        log.warning("owed_step_settled", extra={"uuid": namespace_uuid, "kind": "namespace", "step": namespace_judgements.STEP})
    if withdrawn:
        _settled.add(len(withdrawn), step)
    return OwedStepsTick(settled=len(withdrawn))


async def _settle_on_the_row(settings: Settings, database: Database, record: TrashRecord, *, restored: bool) -> bool:
    """Settle ``record``'s step on its row once the store holds what the step asked; whether this tick settled it.

    A DESTROYED TABLE WHOSE LOCATION HOLDS ONLY ITS RESERVATION MARKER IS ENDED HERE: the purge deletes a dataset and
    refuses a place holding anything else, so a row left on a declaration's marker would keep that location's claim
    for good. A place the destroy emptied is settled like any other, for the purge to end with its data directories.

    Raises:
        OSError: The store refused a listing or a delete; the step stays owed.
    """
    destroyed = record.owed_step == "drop" and record.kind == "table" and record.is_residue
    if destroyed and record.location and await run_in_threadpool(destroy.holds_only_its_marker, record.location, settings.storage_options()):
        await object_endings.end_what_it_keeps(settings, database, "table", uuid=record.uuid)
        return True
    async with database.writing() as session:
        return await trashing.settle(session, record, restored=restored)


async def _withdrawn_or_waiting(ctx: Tick, database: Database, record: TrashRecord) -> bool:
    """A dropped namespace that still holds something: wait where everything in it is owed a drop of its own, and
    withdraw the namespace's drop where anything else stands in it. Whether the drop was withdrawn.

    A CASCADE MARKS WHAT IT LISTED, and nothing stops a create under the namespace between the listing and the mark. The
    backend then refuses the namespace's drop for as long as that object stands, and no request acts on a row owed a
    step, so the namespace would stay marked dropped, standing, for good. The drop is withdrawn in the transaction
    that owes its ``namespace_undropped``: the tables the cascade detached stay in the trash, each restored by its own
    undrop.
    """
    segments = parse_identifier(record.id)
    ns = await namespace_for_table(ctx.request, ctx.settings, segments)
    resolver = Resolver(ctx.request, ctx.settings)
    listed = [await _uuid_standing(resolver, kind, name) for kind, name in await run_in_threadpool(collect_descendants, ns, segments)]
    # One that went since the listing holds the namespace no longer.
    standing = {each for each in listed if each is not None}
    event = CatalogControlEvent(
        action="namespace_undropped",
        object_type="namespace",
        object_id=fga_ids.namespace_object(record.uuid),
        object_name=record.id,
        object_uuid=record.uuid,
        namespace_uuid=record.namespace_uuid,
        actor=None,
        extra={"namespaces": 1, "tables": 0, "declared_only_skipped": 0, "drop_withdrawn": True},
    )
    async with database.writing() as session:
        if await trashing.owed_a_drop(session, standing - {_UNIDENTIFIED}) == standing:
            # Emptied since the refusal, or holding only objects whose own drops are owed: behind every other step.
            await trashing.keep_owed(session, record, older_than=LEASE)
            return False
        owed = await ctx.control.owe(session, event) if await trashing.withdraw_drop(session, record) else None
    await ctx.control.send(owed)
    return owed is not None


async def _uuid_standing(resolver: Resolver, kind: str, name: list[str]) -> str | None:
    """The uuid of the ``kind`` object standing under ``name``: ``None`` for one that went since it was listed, and
    :data:`_UNIDENTIFIED` for one standing under no uuid, which no drop can have marked."""
    if kind == "namespace":
        try:
            return await resolver.namespace_uuid(name)
        except UnidentifiedObjectError:
            return _UNIDENTIFIED
    try:
        resolved = await resolver.table_now(name)
    except TableNotFoundError, NamespaceNotFoundError:
        return None
    if resolved.location is None:
        return None
    return resolved.uuid or _UNIDENTIFIED


async def _kept_for_the_next_tick(database: Database, record: TrashRecord) -> None:
    """Move the unsettled step behind the others owed, so a batch of steps that cannot settle starves none that can; a
    database that does not answer leaves it where it was."""
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await trashing.keep_owed(session, record, older_than=LEASE)


async def _take_the_step(ctx: Tick, record: TrashRecord, *, database: Database) -> bool:
    """Do what the store still lacks of the step ``record`` is owed; whether its object stands under its uuid after it.

    Raises:
        NamespaceNotEmptyError: A dropped namespace still holds something, so its drop stays owed.
        PermissionDeniedError: The object's warehouse is deactivated, so nothing of it is read.
    """
    standing = await _standing_names(ctx.request, ctx.settings, record, database=database)
    if record.owed_step != "drop":
        return bool(standing)
    for segments in standing:
        ns = await namespace_for_table(ctx.request, ctx.settings, segments)
        if record.kind == "table":
            with suppress(TableNotFoundError):
                await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
        else:
            await _detach_the_unidentified(ctx, ns, database, segments=segments, cascade=record.cascade or record.uuid)
            with suppress(NamespaceNotFoundError):
                await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))
    return False


async def _detach_the_unidentified(ctx: Tick, ns: LanceNamespace, database: Database, *, segments: list[str], cascade: str) -> None:
    """Detach each table no uuid identifies under the namespace ``segments``, whose cascade's drop is owed, and announce
    each as the estate admin's deregister announces one: its ``table_deregistered``, filed before the detach and sent only
    where this tick detached it, so a follower sees the name go once, whichever of the door, this tick and the relay
    tells it.

    Each is filed as the cascade's door filed it, on the namespace the cascade dropped (``cascade``, its uuid) and with
    the same evidence, so the door's row still standing is this filing's event (`Announcer.announcing`): taken over
    inside the door's lease, judged and settled past it, and never told a second time by the relay. A table whose name
    left since the listing is detached by no one here, and its row, never tried, is deleted.

    Its cascade listed them and detaches them after its mark, which owes the namespace's drop, and no row of theirs is owed
    a step, so a cascade that stopped before them leaves them to this drop, which the backend refuses while they stand. A
    namespace under it with no uuid, or an object gone since the listing, leaves them to the drop's refusal.

    Raises:
        ServiceUnavailableError: The store, OpenFGA or the catalog's database did not answer the filing; nothing of the
            table was changed, and the drop stays owed.
    """
    try:
        listed = await objects.identify_descendants(ns, database, await run_in_threadpool(collect_descendants, ns, segments))
    except UnidentifiedObjectError, NamespaceNotFoundError, TableNotFoundError:
        return
    if not listed.unidentified:
        return
    # A door's announcer, for a change no caller asked for: the tick's scope carries no originator and no bearer.
    announcer = await get_announcer(
        ctx.request,
        settings=ctx.settings,
        client=await get_fga_client(ctx.request),
        database=database,
        resolver=Resolver(ctx.request, ctx.settings),
        control=ctx.control,
    )
    target = fga_ids.object_of("namespace", cascade)
    for table in listed.unidentified:
        detached = unidentified_table_deregistered(table.segments, location=table.location, actor=None)
        async with announcer.announcing(door="drop_namespace", target=target, announcements=[detached]) as filing, filing.changing():
            if await detach_unidentified_table(ns, ctx.settings, database, table=table, forget_base_record=False):
                await filing.send(detached)


async def _standing_names(request: Request, settings: Settings, record: TrashRecord, *, database: Database) -> list[list[str]]:
    """Each name the object ``record`` names resolves under now: the one it was dropped as, and for a table the one its
    row holds it under, where that is another."""
    resolver = Resolver(request, settings)
    names = [parse_identifier(record.id)]
    if record.kind == "namespace":
        return [name for name in names if await resolver.namespace_uuid(name) == record.uuid]
    async with database.reading() as session:
        row = (await table_rows.of_uuids(session, [record.uuid])).get(record.uuid)
    if row is not None and row.segments not in names:
        names.append(row.segments)
    standing: list[list[str]] = []
    for name in names:
        try:
            resolved = await resolver.table_now(name)
        except TableNotFoundError, NamespaceNotFoundError:
            continue
        if resolved.location is not None and resolved.uuid == record.uuid:
            standing.append(name)
    return standing
