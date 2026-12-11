"""Every change the catalog makes to a governed object's trash, each one statement on its row (``rask.governed_objects``,
ADR 0230 §1).

A drop, an undrop and a release each need a step outside the database: the table's ``__manifest`` row, or its grants. No
transaction is held across such a step (ADR 0230 §10). The request instead claims the row for its step in one statement
whose condition is the whole judgement (``owed_step``), takes the step, and confirms it in a second. While a step is owed
no other request acts on the object, so of two requests racing for one object exactly one statement finds its condition
true, and a request that died between its two statements leaves a row the catalog settles on its own
(`catalog.api.owed_steps`). Every deadline is judged on the database's clock, the one clock every replica shares.
"""

import uuid as uuids
from collections.abc import Collection, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any, Final

from lance_namespace import LanceNamespaceError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Boolean, ColumnElement, Text, Uuid, and_, any_, case, column, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.records import trash
from lakehouse.records.governed_objects import GovernedObjectRow, OwedStep
from lakehouse.records.trash import TrashKind, TrashRecord


__all__ = [
    "Dropped",
    "claim_release",
    "claim_undrop",
    "confirm_drops",
    "confirm_release",
    "confirm_undrop",
    "finish_undrop",
    "keep_owed",
    "leave_to_the_catalog",
    "left_owed",
    "mark_dropped",
    "note_refusal",
    "owed_a_drop",
    "refused_as",
    "settle",
    "step_held_for",
    "withdraw_drop",
    "withdraw_step",
]

Row: Final = GovernedObjectRow
#: A row back in the state of a live object's: what an undrop, a settled undrop and a withdrawn drop leave. The row is
#: reset, never deleted, since what an object keeps under its row (the branches a recoverable delete hid,
#: ``rask.hidden_branches``) is deleted with it and stays the object's once it is live again.
_LIVE: Final = frozendict(
    dropped_at=None,
    deadline=None,
    dropped_by=None,
    dropped_as=None,
    location=None,
    namespace_uuid=None,
    cascade=None,
    properties=None,
    residue=False,
    drop_id=None,
    owed_step=None,
    owed_by=None,
    owed_since=None,
    released_at=None,
    refusals=0,
    refused_at=None,
    refusal=None,
    # A table that leaves the trash is another state of the row a door resolved it at, which an open then refuses.
    revision=col(Row.revision) + 1,
)
#: The steps of the trash. A change of a live table's name is owed on the same row and settled by
#: `catalog.services.table_rows`, never here.
_TRASH_STEPS: Final = ("drop", "undrop", "release")
#: An owed step's start once its request handed it over: before any lease the catalog waits out.
_LEASE_PASSED: Final = datetime(1970, 1, 1, tzinfo=UTC)


class Dropped(BaseModel):
    """What a drop keeps of one object, as its row will hold it."""

    model_config = ConfigDict(frozen=True)

    kind: TrashKind
    uuid: str
    #: The canonical id the object is dropped under.
    dropped_as: str
    location: str = ""
    dropped_by: str | None
    namespace_uuid: str | None = None
    cascade: str | None = None
    properties: dict[str, str] | None = None
    #: Bytes to delete, never to restore: a destroying drop's.
    residue: bool = False
    #: A table's row as the door that drops it read it, so a drop lands only on the table it resolved; ``None`` drops
    #: the row at whatever revision it holds under ``dropped_as``, as a cascade that listed it does.
    revision: int | None = None


def _key(uuid: str) -> uuids.UUID:
    return uuids.UUID(uuid)


def _among(keys: Collection[str]) -> ColumnElement[bool]:
    # One array, since a list bound one parameter per object stops at the 65,535 parameters a statement may carry.
    return col(Row.object_uuid) == any_(literal([_key(each) for each in keys], ARRAY(Uuid)))


#: How many objects one mark statement carries: each binds about twenty parameters, of the 65,535 a statement may.
_MARKED_AT_ONCE: Final = 1000
#: The columns a mark writes on a row that already stands (one a protection wrote). Its protection is not among them: a
#: forced recoverable drop overrides it and keeps it, so an undrop restores the object as protected as it was.
_MARKED_COLUMNS: Final = frozenset(
    {
        "dropped_at",
        "deadline",
        "dropped_by",
        "dropped_as",
        "location",
        "namespace_uuid",
        "cascade",
        "properties",
        "residue",
        "drop_id",
        "owed_step",
        "owed_by",
        "owed_since",
        "released_at",
        "refusals",
        "refused_at",
        "refusal",
    }
)


def _values(dropped: Dropped, *, drop: str, grace_days: float) -> dict[str, Any]:
    # The transaction's start, read once: a deadline is its drop's time plus the grace exactly, and a cascade marked
    # over several statements owes every step from one instant, so the step its root holds times them all.
    now = func.now()
    return {
        "object_uuid": _key(dropped.uuid),
        "kind": dropped.kind,
        "dropped_at": now,
        "deadline": now + timedelta(days=grace_days),
        "dropped_by": dropped.dropped_by,
        "dropped_as": dropped.dropped_as,
        "location": dropped.location.rstrip("/") or None,
        "namespace_uuid": _key(dropped.namespace_uuid) if dropped.namespace_uuid else None,
        "cascade": _key(dropped.cascade) if dropped.cascade else None,
        "properties": dict(dropped.properties) if dropped.properties else None,
        "residue": dropped.residue,
        "drop_id": drop,
        "owed_step": "drop",
        "owed_by": drop,
        "owed_since": now,
        "released_at": None,
        "refusals": 0,
        "refused_at": None,
        "refusal": None,
    }


async def mark_dropped(session: AsyncSession, objects: Sequence[Dropped], *, drop: str, grace_days: float, force: bool) -> set[str]:
    """Mark each of ``objects`` dropped by the drop ``drop``, recoverable for ``grace_days``, and owe that drop's detach
    on each; the uuids it marked.

    One statement judges each object, and its condition is the drop's whole judgement: the object is not in the trash
    already, its row owes no step, and it is unprotected unless ``force`` overrides its protection. So a protection armed
    before the statement refuses the drop and one armed after finds the object dropped; a protection ``force`` overrode
    stays armed on a recoverable drop's row, so an undrop restores it, and ends with a residue's. A namespace's row owing
    a step is held by the drift repair's judgement (``namespace_judgements``), which a mark must not change under it, for
    at most a request's lease. A table's
    row stands from the door that made it, and its mark lands only where the row still holds the name the drop read, owes
    no change of it, and holds the revision the door read where it names one, so a rename landed since refuses the drop.
    A caller that needs all or nothing compares the answer with what it asked and raises inside its transaction. A
    cascade's objects go :data:`_MARKED_AT_ONCE` to a statement, under the parameters one statement may carry.
    """
    marked: set[str] = set()
    tables = [each for each in objects if each.kind == "table"]
    # In uuid order, the order the drift repair's claim takes namespace rows in, so the two never wait on each other in
    # opposite orders.
    namespaces = sorted((each for each in objects if each.kind != "table"), key=lambda each: _key(each.uuid))
    allowed = col(Row.dropped_at).is_(None) if force else and_(col(Row.dropped_at).is_(None), col(Row.protected).is_(False))
    for batch in batched(namespaces, _MARKED_AT_ONCE, strict=False):
        statement = insert(Row).values([_values(dropped, drop=drop, grace_days=grace_days) for dropped in batch])
        kept = {column.name: column for column in statement.excluded if column.name in _MARKED_COLUMNS}
        unowed = and_(allowed, col(Row.owed_step).is_(None))
        done = await session.exec(statement.on_conflict_do_update(index_elements=["object_uuid"], set_=kept, where=unowed).returning(col(Row.object_uuid)))
        marked.update(str(each) for each in done.scalars().all())
    for batch in batched(tables, _MARKED_AT_ONCE, strict=False):
        marked |= await _mark_tables(session, batch, drop=drop, grace_days=grace_days, allowed=allowed)
    return marked


async def _mark_tables(session: AsyncSession, batch: Sequence[Dropped], *, drop: str, grace_days: float, allowed: ColumnElement[bool]) -> set[str]:
    # One statement for the batch: the tables' own values ride as one JSON parameter, read back as a relation.
    now = func.now()
    asked = (
        func.jsonb_to_recordset(literal([_asked(dropped) for dropped in batch], JSONB))
        .table_valued(
            column("object_uuid", Uuid),
            column("dropped_as", Text),
            column("dropped_by", Text),
            column("location", Text),
            column("namespace_uuid", Uuid),
            column("cascade", Uuid),
            column("residue", Boolean),
            column("revision", BigInteger),
        )
        .render_derived(name="asked", with_types=True)
    )
    same_table = and_(
        col(Row.object_uuid) == asked.c.object_uuid,
        col(Row.kind) == "table",
        col(Row.name) == asked.c.dropped_as,
        col(Row.owed_step).is_(None),
        or_(asked.c.revision.is_(None), col(Row.revision) == asked.c.revision),
        allowed,
    )
    marking = (
        update(Row)
        .where(same_table)
        .values(
            # A residue's drop is no recoverable one, so nothing restores the protection it overrode.
            protected=and_(col(Row.protected), ~asked.c.residue),
            protected_by=case((asked.c.residue, None), else_=col(Row.protected_by)),
            dropped_at=now,
            deadline=now + timedelta(days=grace_days),
            dropped_by=asked.c.dropped_by,
            dropped_as=asked.c.dropped_as,
            location=asked.c.location,
            namespace_uuid=asked.c.namespace_uuid,
            cascade=asked.c.cascade,
            properties=None,
            residue=asked.c.residue,
            drop_id=drop,
            owed_step="drop",
            owed_by=drop,
            owed_since=now,
            released_at=None,
            refusals=0,
            refused_at=None,
            refusal=None,
            revision=col(Row.revision) + 1,
        )
        .returning(col(Row.object_uuid))
    )
    done = await session.exec(marking)
    return {str(each) for each in done.scalars().all()}


def _asked(dropped: Dropped) -> dict[str, Any]:
    return {
        "object_uuid": dropped.uuid,
        "dropped_as": dropped.dropped_as,
        "dropped_by": dropped.dropped_by,
        "location": dropped.location.rstrip("/") or None,
        "namespace_uuid": dropped.namespace_uuid,
        "cascade": dropped.cascade,
        "residue": dropped.residue,
        "revision": dropped.revision,
    }


async def refused_as(session: AsyncSession, object_uuids: Collection[str]) -> tuple[set[str], set[str]]:
    """Why :func:`mark_dropped` left some of ``object_uuids`` unmarked: those a protection guards, and those already in
    the trash."""
    if not object_uuids:
        return set(), set()
    rows = await session.exec(select(Row.object_uuid, Row.protected, Row.dropped_at).where(_among(object_uuids)))
    found = rows.all()
    protected = {str(key) for key, armed, dropped_at in found if dropped_at is None and armed}
    trashed = {str(key) for key, _, dropped_at in found if dropped_at is not None}
    return protected, trashed


async def _confirm(session: AsyncSession, where: ColumnElement[bool], *, step: OwedStep, by: str, values: dict[str, Any]) -> set[str]:
    owed = and_(where, col(Row.owed_step) == step, col(Row.owed_by) == by)
    done = await session.exec(update(Row).where(owed).values(owed_step=None, owed_by=None, owed_since=None, **values).returning(col(Row.object_uuid)))
    return {str(each) for each in done.scalars().all()}


async def confirm_drops(session: AsyncSession, object_uuids: Collection[str], *, drop: str) -> set[str]:
    """Confirm the detach the drop ``drop`` owed on each of ``object_uuids``; the uuids it confirmed. One the catalog
    settled meanwhile is confirmed already and is not among them."""
    if not object_uuids:
        return set()
    return await _confirm(session, _among(object_uuids), step="drop", by=drop, values={})


def _restorable() -> ColumnElement[bool]:
    return and_(
        col(Row.dropped_at).is_not(None),
        col(Row.owed_step).is_(None),
        col(Row.released_at).is_(None),
        col(Row.residue).is_(False),
        col(Row.deadline) > func.clock_timestamp(),
    )


async def _claim(session: AsyncSession, where: ColumnElement[bool], *, step: OwedStep, by: str) -> list[TrashRecord]:
    claimed = update(Row).where(where).values(owed_step=step, owed_by=by, owed_since=func.clock_timestamp()).returning(Row, func.clock_timestamp())
    rows = await session.exec(claimed)
    return [trash.record(row, read_at=read_at) for row, read_at in rows.all()]


async def claim_undrop(session: AsyncSession, object_uuids: Collection[str], *, by: str) -> list[TrashRecord]:
    """Claim each of ``object_uuids`` for the undrop ``by``, where it is restorable: in the trash inside its deadline, not
    released, not residue, and owed no step. What it claimed; a caller that needs all of them compares and raises inside
    its transaction."""
    if not object_uuids:
        return []
    return await _claim(session, and_(_among(object_uuids), _restorable()), step="undrop", by=by)


async def confirm_undrop(session: AsyncSession, object_uuids: Collection[str], *, by: str) -> set[str]:
    """Return the row of each of ``object_uuids`` the undrop ``by`` claimed to a live object's, its object being live
    again; the uuids it returned. A protection the drop overrode is still on the row, so the object is live protected."""
    if not object_uuids:
        return set()
    owed = and_(_among(object_uuids), col(Row.owed_step) == "undrop", col(Row.owed_by) == by)
    done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    return {str(each) for each in done.scalars().all()}


async def finish_undrop(session: AsyncSession, object_uuids: Collection[str], *, by: str) -> set[str]:
    """Return the row of each of ``object_uuids`` to a live object's, its object being live again: those the undrop ``by`` still holds its
    claim on, and those whose claim the catalog withdrew as lapsed, which stand in the trash owed no step with their
    grants unreleased. The uuids it could not finish: each still in the trash, a release having taken its grants or
    another request its row. One the catalog settled as restored holds a live object's row and is finished."""
    left = set(object_uuids) - await confirm_undrop(session, object_uuids, by=by)
    if not left:
        return set()
    lapsed = and_(_among(left), col(Row.dropped_at).is_not(None), col(Row.owed_step).is_(None), col(Row.released_at).is_(None))
    done = await session.exec(update(Row).where(lapsed).values(**_LIVE).returning(col(Row.object_uuid)))
    left -= {str(each) for each in done.scalars().all()}
    return await trash.kept_among(session, left)


async def claim_release(session: AsyncSession, uuid: str, *, kind: TrashKind, by: str) -> TrashRecord | None:
    """Claim the ``kind`` object ``uuid`` names for the release ``by``, where its deadline has passed, its grants still
    stand and it is owed no step; ``None`` where it is not so."""
    due = and_(
        col(Row.object_uuid) == _key(uuid),
        col(Row.kind) == kind,
        col(Row.dropped_at).is_not(None),
        col(Row.owed_step).is_(None),
        col(Row.released_at).is_(None),
        col(Row.deadline) <= func.clock_timestamp(),
    )
    claimed = await _claim(session, due, step="release", by=by)
    return claimed[0] if claimed else None


async def confirm_release(session: AsyncSession, uuid: str, *, by: str) -> bool:
    """Stamp the object ``uuid`` names released, its grants revoked by the release ``by``; whether that release still
    owed it."""
    return bool(await _confirm(session, col(Row.object_uuid) == _key(uuid), step="release", by=by, values={"released_at": func.clock_timestamp()}))


async def withdraw_step(session: AsyncSession, object_uuids: Collection[str], *, step: OwedStep, by: str) -> set[str]:
    """Give up the ``step`` the request ``by`` claimed on each of ``object_uuids`` and did not take, leaving each as it was
    before the claim; the uuids it withdrew from. Never a drop's: a marked drop is completed, not undone."""
    if not object_uuids or step == "drop":
        return set()
    return await _confirm(session, _among(object_uuids), step=step, by=by, values={})


async def note_refusal(session: AsyncSession, uuid: str, *, kind: TrashKind, reason: str) -> int | None:
    """Count one more refusal of the trashed ``kind`` object ``uuid`` names, with why; how many it has now, or ``None``
    when no drop keeps it."""
    trashed = and_(col(Row.object_uuid) == _key(uuid), col(Row.kind) == kind, col(Row.dropped_at).is_not(None))
    noted = update(Row).where(trashed).values(refusals=col(Row.refusals) + 1, refused_at=func.clock_timestamp(), refusal=reason[:500])
    counted = await session.exec(noted.returning(col(Row.refusals)))
    return counted.scalars().first()


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[TrashRecord]:
    """At most ``limit`` objects owed a step for longer than ``older_than``, the longest owed first: past it the request
    that claimed the step has stopped, and the step is the catalog's to settle."""
    # The statement's own start, which the planner reads once: the index on the owed rows then bounds the scan.
    stale = and_(col(Row.owed_step).in_(_TRASH_STEPS), col(Row.owed_since) < func.statement_timestamp() - older_than)
    oldest_first = (col(Row.owed_since), col(Row.object_uuid))
    rows = await session.exec(select(Row, func.clock_timestamp()).where(stale).order_by(*oldest_first).limit(limit))
    return [trash.record(row, read_at=read_at) for row, read_at in rows.all()]


async def leave_to_the_catalog(database: Database, object_uuids: Collection[str], *, by: str) -> None:
    """Hand each step the request ``by`` still owes on ``object_uuids`` to the catalog at once: a request that fails
    after its mark acts no further, so its steps need not wait out the lease a stopped request is given. Where the
    database does not answer, the lease hands them over."""
    if not object_uuids:
        return
    owed = and_(_among(object_uuids), col(Row.owed_step).is_not(None), col(Row.owed_by) == by)
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await session.exec(update(Row).where(owed).values(owed_since=_LEASE_PASSED))


async def step_held_for(database: Database, object_uuid: str, *, by: str, within: timedelta) -> timedelta | None:
    """How much longer the drop ``by`` holds the step it owes on the object ``object_uuid`` names, of the ``within`` a
    drop holds one for, on the database's clock; ``None`` where the step is no longer its own. What a request asks
    before a write the backend takes by name, since past the lease the catalog settles the step and the name may name
    another object.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = and_(col(Row.object_uuid) == _key(object_uuid), col(Row.owed_step) == "drop", col(Row.owed_by) == by)
    async with database.reading() as session:
        left = (await session.exec(select(col(Row.owed_since) + within - func.clock_timestamp()).where(held))).first()
    return left


async def owed_a_drop(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of ``object_uuids`` name an object a drop still owes its detach on."""
    if not object_uuids:
        return set()
    owed = await session.exec(select(Row.object_uuid).where(_among(object_uuids), col(Row.owed_step) == "drop"))
    return {str(each) for each in owed.all()}


async def withdraw_drop(session: AsyncSession, record: TrashRecord) -> bool:
    """Withdraw the drop ``record`` was read owed, its row returned to a live object's, where it is still owed to the same request: the
    object stands as an undrop leaves one, under no protection, the mark having ended it, and what its cascade
    detached stays in the trash under that drop, each restored by its own undrop. Whether it withdrew it."""
    owed = and_(col(Row.object_uuid) == _key(record.uuid), col(Row.owed_step) == "drop", col(Row.owed_by) == record.owed_by)
    done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def keep_owed(session: AsyncSession, record: TrashRecord, *, older_than: timedelta) -> None:
    """Leave the step ``record`` was read owed for the next tick, behind every step owed as long: its start moves to
    the newest instant still past ``older_than``, so a step the catalog cannot settle yet keeps none of the others
    waiting behind it."""
    owed = and_(col(Row.object_uuid) == _key(record.uuid), col(Row.owed_step) == record.owed_step, col(Row.owed_by) == record.owed_by)
    await session.exec(update(Row).where(owed).values(owed_since=func.clock_timestamp() - older_than))


async def settle(session: AsyncSession, record: TrashRecord, *, restored: bool) -> bool:
    """Settle the step ``record`` was read owed, where it is still owed to the same request: a drop's is confirmed, an
    undrop's returns the row to a live object's where the object is ``restored`` and is withdrawn where it is not, and a release's is
    withdrawn. Whether it settled it; a step its own request finished meanwhile is left as that request left it."""
    owed = and_(col(Row.object_uuid) == _key(record.uuid), col(Row.owed_step) == record.owed_step, col(Row.owed_by) == record.owed_by)
    if record.owed_step == "undrop" and restored:
        done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    else:
        done = await session.exec(update(Row).where(owed).values(owed_step=None, owed_by=None, owed_since=None).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None
