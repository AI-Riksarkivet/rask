"""Reads and writes the rows of `rask.events_owed`, the events the catalog has yet to publish on the bus.

A change recorded in the catalog's database writes its event in the same transaction, `owed` from the start. A change made
in OpenFGA or the object store writes its event `intended` first and marks it `owed` once the change is made. An event ends
`sent`, or `refused` when the bus can never take it.

An event id has one row, and only what that row holds is published under it. Every function runs in its caller's
transaction, so publish after the transaction and not inside it.
"""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, Interval, RowMapping, Text, any_, delete, func, literal, literal_column, tuple_, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.events.owed_rows import EventOwedRow, EventState, EventTopic


__all__ = [
    "Backlog",
    "FiledEvent",
    "FilingCursor",
    "HeldEvent",
    "OwedEvent",
    "RefusedEvent",
    "RefusedPage",
    "ask_again",
    "backlog",
    "delete_filing",
    "end_refused",
    "filed_on",
    "filed_on_each",
    "filings_past_lease",
    "hold",
    "intend",
    "mark_filing_owed",
    "mark_owed",
    "mark_refused",
    "mark_sent",
    "owe",
    "owed_batch",
    "prune_sent",
    "refused_page",
]

#: The most characters of a refusal's reason a row keeps.
_MAX_REFUSAL_CHARS: Final = 500


class OwedEvent(BaseModel):
    """One event: its envelope's id, its topic, and the envelope exactly as it is published."""

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(min_length=1)
    topic: EventTopic
    body: str = Field(min_length=1)


class RefusedEvent(BaseModel):
    """An event the bus can never take, and why."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    seq: int
    topic: EventTopic
    body: str
    refusal: str
    owed_at: datetime
    settled_at: datetime


class RefusedPage(BaseModel):
    """One page of refused events, oldest first, and the `seq` to pass as `after` for the next one, `None` at the end."""

    model_config = ConfigDict(frozen=True)

    events: list[RefusedEvent]
    next: int | None


class FiledEvent(BaseModel):
    """An `intended` event. The events one door filed together share a `filing`."""

    model_config = ConfigDict(frozen=True)

    event: OwedEvent
    filing: UUID
    evidence: dict[str, Any]
    #: How long ago it was filed, on the database's clock.
    age_seconds: float
    owed_at: datetime


class FilingCursor(BaseModel):
    """The last filing a pass of `filings_past_lease` read, for the next pass to start after."""

    model_config = ConfigDict(frozen=True)

    owed_at: datetime
    filing: UUID


class Backlog(BaseModel):
    """How many events are owed and refused, and the age of the oldest owed and the oldest intended one."""

    model_config = ConfigDict(frozen=True)

    owed: int = Field(ge=0)
    oldest_owed_seconds: float = Field(ge=0)
    refused: int = Field(ge=0)
    oldest_intended_seconds: float = Field(ge=0)


def _seconds(seconds: float) -> ColumnElement[timedelta]:
    """`seconds` as a Postgres interval."""
    return literal(timedelta(seconds=seconds), Interval())


async def owe(session: AsyncSession, events: Sequence[OwedEvent]) -> list[OwedEvent]:
    """Write `events` as owed, and answer the ones to publish.

    When a row of an id already stands it is kept, and answered as it stands if it is still owed. An event whose row was
    sent or refused is left out of the answer.
    """
    if not events:
        return []
    statement = insert(EventOwedRow).values([{"event_id": event.event_id, "topic": event.topic, "body": event.body, "state": "owed"} for event in events])
    # On a conflict the key is set to itself, because `RETURNING` answers no row for `DO NOTHING`.
    held = await session.exec(
        statement.on_conflict_do_update(index_elements=["event_id"], set_={"event_id": statement.excluded.event_id}).returning(
            col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body), col(EventOwedRow.state)
        )
    )
    return [OwedEvent(event_id=row["event_id"], topic=row["topic"], body=row["body"]) for row in held.mappings() if row["state"] == "owed"]


class HeldEvent(BaseModel):
    """The row of an event id, as `hold` found or wrote it."""

    model_config = ConfigDict(frozen=True)

    event: OwedEvent
    state: EventState
    #: Whether this call wrote the row.
    written: bool


async def hold(session: AsyncSession, event: OwedEvent) -> HeldEvent:
    """Write `event` as owed when no row of its id stands, and otherwise answer the row that does, whatever its state.

    Of two writers at once the second waits for the first to commit, and gets the first's row.
    """
    statement = insert(EventOwedRow).values(event_id=event.event_id, topic=event.topic, body=event.body, state="owed")
    # On a conflict the key is set to itself, because `RETURNING` answers no row for `DO NOTHING`. `xmax` is 0 only on a
    # row this statement inserted.
    held = await session.exec(
        statement.on_conflict_do_update(index_elements=["event_id"], set_={"event_id": statement.excluded.event_id}).returning(
            col(EventOwedRow.event_id),
            col(EventOwedRow.topic),
            col(EventOwedRow.body),
            col(EventOwedRow.state),
            literal_column("xmax = 0").label("written"),
        )
    )
    row = held.mappings().one()
    return HeldEvent(event=OwedEvent(event_id=row["event_id"], topic=row["topic"], body=row["body"]), state=row["state"], written=row["written"])


async def mark_sent(session: AsyncSession, event_ids: Sequence[str]) -> None:
    """Mark the owed events `event_ids` sent. One no longer owed is left as it is."""
    if not event_ids:
        return
    await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id).in_(list(event_ids)), col(EventOwedRow.state) == "owed")
        .values(state="sent", settled_at=func.now())
    )


async def mark_refused(session: AsyncSession, event_id: str, *, reason: str) -> bool:
    """Mark the owed event `event_id` refused for `reason`, and answer whether it was owed."""
    refused = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "owed")
        .values(state="refused", settled_at=func.now(), refusal=reason[:_MAX_REFUSAL_CHARS] or "refused")
        .returning(col(EventOwedRow.event_id))
    )
    return refused.first() is not None


async def owed_batch(session: AsyncSession, topic: EventTopic, *, older_than_seconds: float, limit: int) -> list[OwedEvent]:
    """At most `limit` events owed on `topic` for longer than `older_than_seconds` on the database's clock, in the order written.

    There is no cursor, because rows do not commit in the order of `seq` and one would skip those that commit late.
    """
    rows = await session.exec(
        select(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
        .where(
            col(EventOwedRow.state) == "owed",
            col(EventOwedRow.topic) == topic,
            col(EventOwedRow.owed_at) <= func.now() - _seconds(older_than_seconds),
        )
        .order_by(col(EventOwedRow.seq))
        .limit(limit)
    )
    return [OwedEvent(event_id=event_id, topic=topic, body=body) for event_id, topic, body in rows]


async def prune_sent(session: AsyncSession, *, older_than_days: float) -> int:
    """Delete the events sent more than `older_than_days` ago, and answer how many."""
    pruned = await session.exec(
        delete(EventOwedRow)
        .where(col(EventOwedRow.state) == "sent", col(EventOwedRow.settled_at) < func.now() - _seconds(older_than_days * 86_400))
        .returning(col(EventOwedRow.event_id))
    )
    return len(pruned.all())


async def refused_page(session: AsyncSession, *, after: int | None, limit: int) -> RefusedPage:
    """The next `limit` refused events whose `seq` is past `after`, in the order written."""
    statement = select(EventOwedRow).where(col(EventOwedRow.state) == "refused")
    if after is not None:
        statement = statement.where(col(EventOwedRow.seq) > after)
    rows = list(await session.exec(statement.order_by(col(EventOwedRow.seq)).limit(limit + 1)))
    page = rows[:limit]
    events = [RefusedEvent.model_validate(row.model_dump()) for row in page]
    return RefusedPage(events=events, next=events[-1].seq if len(rows) > limit and events else None)


async def ask_again(session: AsyncSession, event_id: str) -> OwedEvent | None:
    """Mark the refused event `event_id` owed again, from now. `None` when no refused row has the id."""
    owed = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "refused")
        .values(state="owed", settled_at=None, refusal=None, owed_at=func.now())
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = owed.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def end_refused(session: AsyncSession, event_id: str) -> OwedEvent | None:
    """Delete the refused event `event_id` and answer it. `None` when no refused row has the id."""
    ended = await session.exec(
        delete(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "refused")
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = ended.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def intend(session: AsyncSession, filing: UUID, events: Sequence[tuple[OwedEvent, dict[str, Any]]]) -> None:
    """Write `events` as intended under `filing`, each with its evidence.

    A row of the same id that an earlier request left intended is taken over: it gets this filing, evidence and body, and
    its lease starts again. A row that is already owed, sent or refused is left as it is.
    """
    if not events:
        return
    statement = insert(EventOwedRow).values(
        [
            {"event_id": event.event_id, "topic": event.topic, "body": event.body, "state": "intended", "filing": filing, "evidence": evidence}
            for event, evidence in events
        ]
    )
    excluded = statement.excluded
    await session.exec(
        statement.on_conflict_do_update(
            index_elements=["event_id"],
            set_={"filing": excluded.filing, "evidence": excluded.evidence, "body": excluded.body, "owed_at": func.now()},
            where=col(EventOwedRow.state) == "intended",
        )
    )


async def mark_owed(session: AsyncSession, event_id: str, *, body: str | None = None) -> OwedEvent | None:
    """Mark the intended event `event_id` owed from now, replacing its body when `body` is given.

    `None` when no intended row has the id: nothing was filed, or another door or the relay settled it.
    """
    owed = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "intended")
        .values(state="owed", owed_at=func.now(), **({} if body is None else {"body": body}))
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = owed.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def mark_filing_owed(session: AsyncSession, filing: UUID, event_ids: Sequence[str]) -> list[OwedEvent]:
    """Mark those of `event_ids` that `filing` still holds as intended owed from now, and answer them."""
    if not event_ids:
        return []
    owed = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.filing) == filing, col(EventOwedRow.event_id).in_(list(event_ids)), col(EventOwedRow.state) == "intended")
        .values(state="owed", owed_at=func.now())
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    return [OwedEvent.model_validate(dict(row)) for row in owed.mappings()]


async def delete_filing(session: AsyncSession, filing: UUID, *, event_ids: Sequence[str] | None = None) -> int:
    """Delete the events of `filing` still intended, or only those in `event_ids`, and answer how many."""
    statement = delete(EventOwedRow).where(col(EventOwedRow.filing) == filing, col(EventOwedRow.state) == "intended")
    if event_ids is not None:
        statement = statement.where(col(EventOwedRow.event_id).in_(list(event_ids)))
    deleted = await session.exec(statement.returning(col(EventOwedRow.event_id)))
    return len(deleted.all())


def _filed(row: RowMapping) -> FiledEvent:
    return FiledEvent(
        event=OwedEvent(event_id=row["event_id"], topic=row["topic"], body=row["body"]),
        filing=row["filing"],
        evidence=row["evidence"],
        age_seconds=max(float(row["age"]), 0.0),
        owed_at=row["owed_at"],
    )


def _filed_columns() -> tuple[Any, ...]:
    return (
        col(EventOwedRow.event_id),
        col(EventOwedRow.topic),
        col(EventOwedRow.body),
        col(EventOwedRow.filing),
        col(EventOwedRow.evidence),
        col(EventOwedRow.owed_at),
        func.extract("epoch", func.now() - col(EventOwedRow.owed_at)).label("age"),
    )


async def filings_past_lease(session: AsyncSession, *, lease_seconds: float, limit: int, after: FilingCursor | None = None) -> list[FiledEvent]:
    """The intended events of the filings older than the lease on the database's clock, whose doors have stopped.

    Oldest filing first, at most `limit` filings, each read whole. Pass the last one read as `after` to go on past filings
    that could not be settled.
    """
    first = func.min(col(EventOwedRow.owed_at))
    oldest = (
        select(col(EventOwedRow.filing))
        .where(col(EventOwedRow.state) == "intended", col(EventOwedRow.owed_at) <= func.now() - _seconds(lease_seconds))
        .group_by(col(EventOwedRow.filing))
        .order_by(first, col(EventOwedRow.filing))
        .limit(limit)
    )
    if after is not None:
        oldest = oldest.having(tuple_(first, col(EventOwedRow.filing)) > tuple_(literal(after.owed_at), literal(after.filing)))
    rows = await session.exec(
        select(*_filed_columns())
        .where(col(EventOwedRow.state) == "intended", col(EventOwedRow.filing).in_(oldest.scalar_subquery()))
        .order_by(col(EventOwedRow.owed_at), col(EventOwedRow.filing), col(EventOwedRow.seq))
    )
    return [_filed(row) for row in rows.mappings()]


async def filed_on(session: AsyncSession, target: str) -> list[FiledEvent]:
    """The intended events filed on the object `target`, oldest first."""
    return (await filed_on_each(session, [target])).get(target, [])


async def filed_on_each(session: AsyncSession, targets: Collection[str]) -> dict[str, list[FiledEvent]]:
    """The intended events filed on each object of `targets`, oldest first. An object with none is left out."""
    if not targets:
        return {}
    rows = await session.exec(
        select(*_filed_columns())
        .where(col(EventOwedRow.state) == "intended", col(EventOwedRow.evidence)["target"].astext == any_(literal(sorted(set(targets)), ARRAY(Text))))
        .order_by(col(EventOwedRow.owed_at), col(EventOwedRow.seq))
    )
    filed: dict[str, list[FiledEvent]] = {}
    for row in rows.mappings():
        each = _filed(row)
        filed.setdefault(str(each.evidence.get("target")), []).append(each)
    return filed


async def backlog(session: AsyncSession) -> Backlog:
    """Count the backlog, with its ages on the database's clock.

    Each statement filters on one state, so that the partial index of that state serves it.
    """
    owed = select(func.count(), func.extract("epoch", func.now() - func.min(col(EventOwedRow.owed_at)))).where(col(EventOwedRow.state) == "owed")
    refused = select(func.count()).where(col(EventOwedRow.state) == "refused").select_from(EventOwedRow)
    intended = select(func.extract("epoch", func.now() - func.min(col(EventOwedRow.owed_at)))).where(col(EventOwedRow.state) == "intended")
    count, oldest = (await session.exec(owed.select_from(EventOwedRow))).one()
    waited = (await session.exec(intended.select_from(EventOwedRow))).one()
    return Backlog(
        owed=count,
        oldest_owed_seconds=max(float(oldest or 0), 0.0),
        refused=(await session.exec(refused)).one(),
        oldest_intended_seconds=max(float(waited or 0), 0.0),
    )
