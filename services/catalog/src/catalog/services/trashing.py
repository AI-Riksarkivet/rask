"""The changes of a governed object's trash, each one statement on its row (ADR 0230 §1).

A drop, an undrop and a release also change `__manifest` or OpenFGA, and no transaction is held across that. The request
claims the row for its step in one statement, takes the step, and confirms it in a second. While a step is owed no other
request acts on the object. `catalog.api.owed_steps` settles a step whose request stopped.
"""

import uuid as uuids
from collections.abc import Collection, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any, Final

from lance_namespace import LanceNamespaceError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Boolean, ColumnElement, Text, Uuid, and_, any_, case, column, func, literal, not_, or_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import protections
from catalog.services.request_lease import LEASE
from lakehouse.database import Database
from lakehouse.naming import CATALOG_DELIMITER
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
    "owed_the_step",
    "refused_as",
    "settle",
    "step_held_for",
    "topmost_of_undrop",
    "withdraw_drop",
    "withdraw_step",
]

Row: Final = GovernedObjectRow
#: The columns of a row whose object is live again. The row is reset and must not be deleted, because the rows beneath it,
#: such as the object's hidden branches, would be deleted with it.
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
    # A request that resolved the table before it left the trash is then refused when it opens it.
    revision=col(Row.revision) + 1,
)
#: The steps settled here. Those of a live table's name are owed on the same row and belong to `catalog.services.table_rows`.
_TRASH_STEPS: Final = ("drop", "undrop", "release")
#: The start given to a step its request hands over, so that its lease has already passed.
_LEASE_PASSED: Final = datetime(1970, 1, 1, tzinfo=UTC)


class Dropped(BaseModel):
    """What a drop records of one object."""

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
    #: The drop destroys: the bytes are deleted and cannot be restored.
    residue: bool = False
    #: The revision a table's row must still have, or the drop does not land. `None` accepts any revision, as long as the
    #: row still holds the name `dropped_as`.
    revision: int | None = None


def _key(uuid: str) -> uuids.UUID:
    return uuids.UUID(uuid)


def _among(keys: Collection[str]) -> ColumnElement[bool]:
    # Bound as one array, because a statement takes at most 65,535 parameters.
    return col(Row.object_uuid) == any_(literal([_key(each) for each in keys], ARRAY(Uuid)))


#: How many objects one statement marks. Each binds about twenty parameters, and a statement takes at most 65,535.
_MARKED_AT_ONCE: Final = 1000
#: The columns a mark writes on a row that exists already. Protection is left out, so that an undrop after a forced drop
#: restores the object still protected.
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
    # `now()` is the transaction's start, so a cascade marked by several statements owes all its steps from one instant and
    # the lease of its root covers them all.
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


async def mark_dropped(session: AsyncSession, objects: Sequence[Dropped], *, drop: str, grace_days: float, force: bool, fence: str | None = None) -> set[str]:
    """Mark each of `objects` dropped and owe its detach to the drop `drop`; the uuids it marked.

    An object is left unmarked when it is in the trash already, owes a step, or is protected and `force` is not set; so is
    a table that no longer has the name or revision the drop read, and a namespace another request is dropping, which has
    fenced it. `fence` is the id of the caller's own fence. A caller that needs all of them compares the answer with what
    it asked and raises inside its transaction, and `refused_as` says why one was left.
    """
    marked: set[str] = set()
    tables = [each for each in objects if each.kind == "table"]
    # The drift repair also locks namespace rows in uuid order. Another order here could deadlock with it.
    namespaces = sorted((each for each in objects if each.kind != "table"), key=lambda each: _key(each.uuid))
    allowed = col(Row.dropped_at).is_(None) if force else and_(col(Row.dropped_at).is_(None), col(Row.protected).is_(False))
    for batch in batched(namespaces, _MARKED_AT_ONCE, strict=False):
        statement = insert(Row).values([_values(dropped, drop=drop, grace_days=grace_days) for dropped in batch])
        kept = {column.name: column for column in statement.excluded if column.name in _MARKED_COLUMNS}
        free = and_(allowed, col(Row.owed_step).is_(None), or_(not_(protections.fence_stands()), col(Row.cascade_fence) == fence))
        done = await session.exec(statement.on_conflict_do_update(index_elements=["object_uuid"], set_=kept, where=free).returning(col(Row.object_uuid)))
        marked.update(str(each) for each in done.scalars().all())
    for batch in batched(tables, _MARKED_AT_ONCE, strict=False):
        marked |= await _mark_tables(session, batch, drop=drop, grace_days=grace_days, allowed=allowed)
    return marked


async def _mark_tables(session: AsyncSession, batch: Sequence[Dropped], *, drop: str, grace_days: float, allowed: ColumnElement[bool]) -> set[str]:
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
            # A destroyed table cannot be restored, so its protection ends with it.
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
    """Why `mark_dropped` left some of `object_uuids` unmarked: the protected ones, and those already in the trash."""
    if not object_uuids:
        return set(), set()
    rows = await session.exec(select(Row.object_uuid, Row.protected, Row.dropped_at).where(_among(object_uuids)))
    found = rows.all()
    protected = {str(key) for key, armed, dropped_at in found if dropped_at is None and armed}
    trashed = {str(key) for key, _, dropped_at in found if dropped_at is not None}
    return protected, trashed


async def _confirm(session: AsyncSession, where: ColumnElement[bool], *, step: OwedStep, by: str, values: dict[str, Any]) -> set[str]:
    owed = and_(where, col(Row.owed_step) == step, col(Row.owed_by) == by)
    # Lock namespaces before tables, in uuid order, as `mark_dropped` does; another order could deadlock with it.
    # `key_share` asks for the lock the update takes anyway, so holders of a key-share lock are not made to wait.
    held = select(Row.object_uuid).where(owed).order_by(col(Row.kind), col(Row.object_uuid)).with_for_update(key_share=True).cte("held")
    confirming = update(Row).where(col(Row.object_uuid).in_(select(held.c.object_uuid)), owed)
    done = await session.exec(confirming.values(owed_step=None, owed_by=None, owed_since=None, **values).returning(col(Row.object_uuid)))
    return {str(each) for each in done.scalars().all()}


async def confirm_drops(session: AsyncSession, object_uuids: Collection[str], *, drop: str) -> set[str]:
    """Confirm the detach the drop `drop` owed on each object; the uuids it confirmed, without any settled already."""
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
    """Claim each object that can be restored for the undrop `by`; the records it claimed.

    One can be restored while it is in the trash before its deadline, was not released or destroyed, and owes no step. A
    caller that needs all of them compares and raises inside its transaction.
    """
    if not object_uuids:
        return []
    return await _claim(session, and_(_among(object_uuids), _restorable()), step="undrop", by=by)


async def confirm_undrop(session: AsyncSession, object_uuids: Collection[str], *, by: str) -> set[str]:
    """Make each object the undrop `by` still claims live again, with the protection it had; the uuids it restored."""
    if not object_uuids:
        return set()
    owed = and_(_among(object_uuids), col(Row.owed_step) == "undrop", col(Row.owed_by) == by)
    done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    return {str(each) for each in done.scalars().all()}


async def finish_undrop(session: AsyncSession, object_uuids: Collection[str], *, by: str) -> set[str]:
    """Make each object live again, including one whose lapsed claim was withdrawn; the uuids it could not finish.

    An object is not finished when a release has revoked its grants or another request has claimed its row. It is then
    still in the trash.
    """
    left = set(object_uuids) - await confirm_undrop(session, object_uuids, by=by)
    if not left:
        return set()
    lapsed = and_(_among(left), col(Row.dropped_at).is_not(None), col(Row.owed_step).is_(None), col(Row.released_at).is_(None))
    done = await session.exec(update(Row).where(lapsed).values(**_LIVE).returning(col(Row.object_uuid)))
    left -= {str(each) for each in done.scalars().all()}
    return await trash.kept_among(session, left)


async def claim_release(session: AsyncSession, uuid: str, *, kind: TrashKind, by: str) -> TrashRecord | None:
    """Claim a dropped object for the release `by`; `None` unless its deadline has passed, it is unreleased and owes no step."""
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
    """Record that the release `by` has revoked the object's grants; whether that release still owed it."""
    return bool(await _confirm(session, col(Row.object_uuid) == _key(uuid), step="release", by=by, values={"released_at": func.clock_timestamp()}))


async def withdraw_step(session: AsyncSession, object_uuids: Collection[str], *, step: OwedStep, by: str) -> set[str]:
    """Give up a `step` the request `by` claimed and did not take; the uuids it withdrew from.

    A drop's step is never withdrawn here, because its mark has already dropped the object.
    """
    if not object_uuids or step == "drop":
        return set()
    return await _confirm(session, _among(object_uuids), step=step, by=by, values={})


async def note_refusal(session: AsyncSession, uuid: str, *, kind: TrashKind, reason: str) -> int | None:
    """Count one more refusal of a trashed object, with its reason; how many it has now, or `None` when it is not trashed."""
    trashed = and_(col(Row.object_uuid) == _key(uuid), col(Row.kind) == kind, col(Row.dropped_at).is_not(None))
    noted = update(Row).where(trashed).values(refusals=col(Row.refusals) + 1, refused_at=func.clock_timestamp(), refusal=reason[:500])
    counted = (await session.exec(noted.returning(col(Row.refusals)))).scalars().first()
    return counted if isinstance(counted, int) else None


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[TrashRecord]:
    """At most `limit` objects owed a step for longer than `older_than`, the longest owed first."""
    # `statement_timestamp` is stable within the statement, so the index on the owed rows bounds the scan;
    # `clock_timestamp` would not let it.
    stale = and_(col(Row.owed_step).in_(_TRASH_STEPS), col(Row.owed_since) < func.statement_timestamp() - older_than)
    oldest_first = (col(Row.owed_since), col(Row.object_uuid))
    rows = await session.exec(select(Row, func.clock_timestamp()).where(stale).order_by(*oldest_first).limit(limit))
    return [trash.record(row, read_at=read_at) for row, read_at in rows.all()]


async def leave_to_the_catalog(database: Database, object_uuids: Collection[str], *, by: str) -> None:
    """Let the timer settle the steps the request `by` still owes without waiting out the lease; `by` must act no further.

    Where the database does not answer, the steps wait for the lease.
    """
    if not object_uuids:
        return
    owed = and_(_among(object_uuids), col(Row.owed_step).is_not(None), col(Row.owed_by) == by)
    with suppress(LanceNamespaceError):
        async with database.writing() as session:
            await session.exec(update(Row).where(owed).values(owed_since=_LEASE_PASSED))


async def step_held_for(database: Database, object_uuid: str, *, by: str, within: timedelta) -> timedelta | None:
    """How much of the period `within` is left to the drop `by` for its step; `None` when the step is no longer its own.

    Ask this before a write the backend takes by name. Past the lease the timer settles the step, and the name may then
    belong to another object.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    held = and_(col(Row.object_uuid) == _key(object_uuid), col(Row.owed_step) == "drop", col(Row.owed_by) == by)
    async with database.reading() as session:
        left = (await session.exec(select(col(Row.owed_since) + within - func.clock_timestamp()).where(held))).first()
    return left if isinstance(left, timedelta) else None


async def owed_the_step(session: AsyncSession, object_uuids: Collection[str], *, step: OwedStep) -> set[str]:
    """Which of `object_uuids` still owe `step`."""
    if not object_uuids:
        return set()
    owed = await session.exec(select(Row.object_uuid).where(_among(object_uuids), col(Row.owed_step) == step))
    return {str(each) for each in owed.all()}


async def topmost_of_undrop(session: AsyncSession, record: TrashRecord) -> TrashRecord:
    """The topmost namespace above `record` that the same undrop still owes, else `record` itself.

    Whether that one is admitted where it stands decides for everything restored beneath it.
    """
    claimed = and_(col(Row.owed_step) == "undrop", col(Row.owed_by) == record.owed_by, col(Row.kind) == "namespace")
    rows = await session.exec(select(Row, func.clock_timestamp()).where(claimed))
    namespaces = [trash.record(row, read_at=read_at) for row, read_at in rows.all()]
    above = [each for each in namespaces if record.id.startswith(each.id + CATALOG_DELIMITER)]
    return min([record, *above], key=lambda each: each.id.count(CATALOG_DELIMITER))


async def withdraw_drop(session: AsyncSession, record: TrashRecord) -> bool:
    """Make the object of a drop still owed live again, with the protection it had; whether it did.

    What its cascade detached stays in the trash, each object restored by its own undrop.
    """
    owed = and_(col(Row.object_uuid) == _key(record.uuid), col(Row.owed_step) == "drop", col(Row.owed_by) == record.owed_by)
    done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def keep_owed(session: AsyncSession, record: TrashRecord, *, older_than: timedelta) -> None:
    """Leave the step `record` owes for the next tick, behind the others, so it does not keep them waiting."""
    owed = and_(col(Row.object_uuid) == _key(record.uuid), col(Row.owed_step) == record.owed_step, col(Row.owed_by) == record.owed_by)
    await session.exec(update(Row).where(owed).values(owed_since=func.clock_timestamp() - older_than))


async def settle(session: AsyncSession, record: TrashRecord, *, restored: bool) -> bool:
    """Settle the step `record` owes, if the same request still owes it and its lease has passed; whether it did.

    A drop is confirmed. An undrop is confirmed when `restored`, else withdrawn. A release is withdrawn.
    """
    owed = and_(
        col(Row.object_uuid) == _key(record.uuid),
        col(Row.owed_step) == record.owed_step,
        col(Row.owed_by) == record.owed_by,
        col(Row.owed_since) < func.clock_timestamp() - LEASE,
    )
    if record.owed_step == "undrop" and restored:
        done = await session.exec(update(Row).where(owed).values(**_LIVE).returning(col(Row.object_uuid)))
    else:
        done = await session.exec(update(Row).where(owed).values(owed_step=None, owed_by=None, owed_since=None).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None
