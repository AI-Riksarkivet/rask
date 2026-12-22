"""The tick that settles each step a stopped request left owed on an object's row (ADR 0230 §1).

A drop, an undrop and a release claim the row, change `__manifest` or OpenFGA, then confirm. While a step is owed no other
request acts on the object. Past `LEASE`, this tick settles it on what the store shows:

- A drop is completed: its mark committed it. A namespace that still holds something it cannot drop is restored instead.
- An undrop is finished where the object resolves to its uuid again and is admitted there, else withdrawn, which leaves
  the object in the trash.
- A release is withdrawn. The grants it revoked stay revoked, and the next release revokes the rest.

The tick also settles owed changes of a table's name (`catalog.api.name_steps`) and withdraws the lapsed claims of
warehouse creates and of the drift repair.
"""

import logging
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Final

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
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
from catalog.api.authz import object_grants, objects
from catalog.api.dependencies import Resolver, app_wire, get_fga_client, namespace_for_table
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier
from catalog.services import namespace_judgements, request_lease, trashing, warehouses
from catalog.services.announcement_intents import unidentified_table_deregistered
from catalog.services.namespace_subtrees import collect_descendants, detach_unidentified_table
from catalog.services.object_uuids import UnidentifiedObjectError
from catalog.services.tables import destroy, retirement
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import data_directories, table_rows
from lakehouse.records.trash import TrashRecord


log = logging.getLogger(__name__)

#: Seconds between two ticks. The timer cannot be turned off: an object owed a step answers 409 until the step is settled.
PERIOD_SECONDS: Final = 30
#: How long a claimed step belongs to its request.
LEASE: Final[timedelta] = request_lease.LEASE
#: Stands in for the uuid of an object that has none.
_UNIDENTIFIED: Final = ""
#: How many owed steps one tick settles; the rest wait one period.
BATCH_LIMIT: Final = 200

_meter = metrics.get_meter("lance.catalog")
_settled = _meter.create_counter(
    "catalog.owed_steps.settled",
    unit="{step}",
    description="Steps a stopped request left unfinished on a dropped object or a table's name, and lapsed claims of warehouse creates"
    " (step warehouse_claim) and of the drift repair (step judge), that the catalog has settled.",
)
_failed = _meter.create_counter(
    "catalog.owed_steps.failed",
    unit="{step}",
    description="Unfinished steps and lapsed claims (steps warehouse_claim and judge among them) that a tick could not settle;"
    " each is tried again on the next tick.",
)


class OwedStepsTick(BaseModel):
    """How many steps and lapsed claims one tick settled, and how many it could not."""

    settled: int = 0
    failed: int = 0


async def tick(ctx: Tick) -> OwedStepsTick:
    """Settle the steps left owed for longer than `LEASE`, at most `BATCH_LIMIT` of each kind."""
    database = app_wire(ctx.request, "database", Database)
    # First, because a failing read below ends the tick, and a lapsed claim keeps its project undeletable meanwhile.
    claims = await _withdraw_lapsed_claims(database)
    judgements = await _withdraw_lapsed_judgements(database)
    async with database.reading() as session:
        left = await trashing.left_owed(session, older_than=LEASE, limit=BATCH_LIMIT)
    done = OwedStepsTick()
    # Deepest first: a namespace whose undrop is refused is dropped once what the undrop restored in it is detached.
    for record in sorted(left, key=lambda each: -each.id.count(CATALOG_DELIMITER)):
        step = {"lance.catalog.step": record.owed_step or ""}
        try:
            try:
                restored = await _take_the_step(ctx, record, database=database)
            except NamespaceNotEmptyError:
                settled = await _withdrawn_or_waiting(ctx, database, record)
            else:
                settled = await _settle_on_the_row(ctx, database, record, restored=restored)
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
    """Withdraw each claim a stopped warehouse create has held past `LEASE`.

    The claim holds the id and the bucket, and keeps the project from being deleted. A bucket the create made is left as
    it is, for the next create of the warehouse to judge.
    """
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
    """Withdraw each claim a stopped drift repair has held on a namespace's row past `LEASE`.

    Until then a drop or a label change of the namespace answers 409. A repair still running is not cut short: it stops
    acting on its claims after `namespace_judgements.HELD`, which is shorter than the lease.
    """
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


async def _settle_on_the_row(ctx: Tick, database: Database, record: TrashRecord, *, restored: bool) -> bool:
    """Settle `record`'s step on its row once the store holds what the step asked; whether this tick settled it.

    A destroyed table that was only declared holds no data for the purge to delete, so it is ended here and its location
    is free at once.

    Raises:
        OSError: The store refused a listing or a delete; the step stays owed.
    """
    so = ctx.settings.storage_options()
    destroyed = record.owed_step == "drop" and record.kind == "table" and record.is_residue
    if destroyed and record.location and await run_in_threadpool(destroy.holds_only_its_marker, record.location, so):
        if (client := await get_fga_client(ctx.request)) is not None:
            await fga_writes.revoke_object_tuples(client, fga_ids.table_object(record.uuid), actor=name_steps.ACTOR, origin="lifecycle_delete")  # noqa: TID251
        directories = await run_in_threadpool(data_directories.directories_to_end, database, record.location, uuid=record.uuid)
        await run_in_threadpool(partial(destroy.empty_the_place, record.location, so, directories=directories))
        await retirement.end_destroyed(ctx.settings, database, location=record.location, table_uuid=record.uuid)
        return True
    async with database.writing() as session:
        return await trashing.settle(session, record, restored=restored)


async def _withdrawn_or_waiting(ctx: Tick, database: Database, record: TrashRecord) -> bool:
    """Settle a namespace whose drop, or refused undrop, is owed while it still holds something; whether it was settled.

    It waits while everything in it is owed the same step. Anything else in it, such as a table created while the cascade
    ran, keeps the backend from dropping it, so its drop is withdrawn or its undrop finished, and the namespace stands. The
    tables a withdrawn cascade already detached stay in the trash, each restored by its own undrop.
    """
    segments = parse_identifier(record.id)
    ns = await namespace_for_table(ctx.request, ctx.settings, segments)
    resolver = Resolver(ctx.request, ctx.settings)
    listed = [await _uuid_standing(resolver, kind, name) for kind, name in await run_in_threadpool(collect_descendants, ns, segments)]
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
        step = "undrop" if record.owed_step == "undrop" else "drop"
        if await trashing.owed_the_step(session, standing - {_UNIDENTIFIED}, step=step) == standing:
            # Empty by now, or holding only objects owed the same step: try it again after the others.
            await trashing.keep_owed(session, record, older_than=LEASE)
            return False
        # The undrop's request filed its event, and the relay sends it once the row is a live object's.
        if step == "undrop":
            return await trashing.settle(session, record, restored=True)
        owed = await ctx.control.owe(session, event) if await trashing.withdraw_drop(session, record) else None
    await ctx.control.send(owed)
    return owed is not None


async def _uuid_standing(resolver: Resolver, kind: str, name: list[str]) -> str | None:
    """The uuid of the object now named `name`: `None` when it is gone, `_UNIDENTIFIED` when it has none."""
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
    """Move an unsettled step behind the others, so a batch that cannot settle does not starve the rest."""
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await trashing.keep_owed(session, record, older_than=LEASE)


async def _take_the_step(ctx: Tick, record: TrashRecord, *, database: Database) -> bool:
    """Do what the store still lacks of `record`'s step; whether its object stands under its uuid afterwards.

    Raises:
        NamespaceNotEmptyError: A namespace to be dropped still holds something.
        PermissionDeniedError: The object's warehouse is deactivated.
        ServiceUnavailableError: Whether an undrop is admitted could not be read; it stays owed.
    """
    standing = await _standing_names(ctx.request, ctx.settings, record, database=database)
    undropped = record.owed_step == "undrop"
    if record.owed_step == "release" or (undropped and (not standing or await _undrop_admitted(ctx, record, database=database))):
        return bool(standing)
    for segments in standing:
        ns = await namespace_for_table(ctx.request, ctx.settings, segments)
        if record.kind == "table":
            with suppress(TableNotFoundError):
                await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=segments))
        else:
            if not undropped:
                await _detach_the_unidentified(ctx, ns, database, segments=segments, cascade=record.cascade or record.uuid)
            with suppress(NamespaceNotFoundError):
                await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))
    return False


async def _undrop_admitted(ctx: Tick, record: TrashRecord, *, database: Database) -> bool:
    """Whether the undrop owed on `record` passes the check its request makes before finishing.

    Raises:
        ServiceUnavailableError: The check could not be made.
    """
    async with database.reading() as session:
        topmost = await trashing.topmost_of_undrop(session, record)
    ns = await namespace_for_table(ctx.request, ctx.settings, parse_identifier(topmost.id))
    try:
        await object_grants.require_undrop_admitted(ns, Resolver(ctx.request, ctx.settings), topmost)
    except ConcurrentModificationError as refused:
        log.warning("owed_undrop_refused", extra={"uuid": record.uuid, "kind": record.kind, "error": str(refused)[:300]})
        return False
    return True


async def _detach_the_unidentified(ctx: Tick, ns: LanceNamespace, database: Database, *, segments: list[str], cascade: str) -> None:
    """Detach and announce each table without a uuid under the namespace `segments`, so that its owed drop can finish.

    The backend refuses the drop while they exist, and no row of theirs is owed a step of its own. Each event is filed under the
    dropped namespace's uuid (`cascade`) with the evidence the cascade's request used, so it takes over a filing that
    request left and the event is sent once. If a namespace below has no uuid, or an object went meanwhile, nothing is
    detached.

    Raises:
        ServiceUnavailableError: The store, OpenFGA or the database did not answer; the drop stays owed.
    """
    try:
        listed = await objects.identify_descendants(ns, database, await run_in_threadpool(collect_descendants, ns, segments))
    except UnidentifiedObjectError, NamespaceNotFoundError, TableNotFoundError:
        return
    if not listed.unidentified:
        return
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
    """The names `record`'s object resolves under now: the one it was dropped as, and the one a table's row holds."""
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
