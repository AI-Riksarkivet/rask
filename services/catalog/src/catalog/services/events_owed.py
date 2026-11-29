"""The events the catalog owes the bus, rows of ``rask.events_owed`` (ADR 0230 §7): the one seam that writes, settles,
reads and prunes them.

A change whose own record is a row of the catalog's database writes its event in the same transaction (:func:`owe`), so
the change and its event commit together or not at all; a change made in OpenFGA or the object store writes its event in
a transaction of its own right after it. Each row carries the signed envelope exactly as it is published, and one event
id is one row: a write under an id a row already holds keeps that row and answers what it holds. After its transaction
commits a door publishes the row and marks it sent (:func:`mark_sent`); the relay publishes what stays owed, in the
order the rows were written (:func:`owed_batch`), and keeps a row the bus can never take, refused with its reason
(:func:`mark_refused`), until an operator asks for it again (:func:`ask_again`) or ends it (:func:`end_refused`). The relay reads by state, never by a
cursor, so a row that commits after a later one is not passed over.

Every function runs in the session its caller's one transaction holds, and none calls the bus: no transaction is held
across a publish.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, Interval, delete, func, literal, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import EventOwedRow, EventTopic


__all__ = [
    "Backlog",
    "OwedEvent",
    "RefusedEvent",
    "RefusedPage",
    "ask_again",
    "backlog",
    "end_refused",
    "mark_refused",
    "mark_sent",
    "owe",
    "owed_batch",
    "prune_sent",
    "refused_page",
]

#: The most of a refusal's reason a row keeps: its words are the bus's or a verifier's, and a row stays small.
_MAX_REFUSAL_CHARS: Final = 500


class OwedEvent(BaseModel):
    """One event as the catalog owes it: its envelope's id, the lane it goes on, and the signed envelope as published."""

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(min_length=1)
    topic: EventTopic
    body: str = Field(min_length=1)


class RefusedEvent(BaseModel):
    """An event the bus can never take, kept with why."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    seq: int
    topic: EventTopic
    body: str
    refusal: str
    owed_at: datetime
    settled_at: datetime


class RefusedPage(BaseModel):
    """One page of refused events, oldest written first, and the ``seq`` the next page starts after; ``None`` at the end."""

    model_config = ConfigDict(frozen=True)

    events: list[RefusedEvent]
    next: int | None


class Backlog(BaseModel):
    """What the catalog owes the bus now: the rows owed, how long the oldest has been owed, and the rows refused."""

    model_config = ConfigDict(frozen=True)

    owed: int = Field(ge=0)
    oldest_owed_seconds: float = Field(ge=0)
    refused: int = Field(ge=0)


def _seconds(seconds: float) -> ColumnElement[timedelta]:
    """``seconds`` as a Postgres interval the server compares its own clock against."""
    return literal(timedelta(seconds=seconds), Interval())


async def owe(session: AsyncSession, events: Sequence[OwedEvent]) -> list[OwedEvent]:
    """Write ``events`` owed in ``session``'s transaction; the rows of their ids still owed, each as the row holds it.

    An event whose id a row already holds keeps that row, whichever door, finish or retry wrote it first: the answer is
    that row's body while it is owed, and nothing for it once it is sent or refused, so what is published under an id is
    only ever its row's.
    """
    if not events:
        return []
    statement = insert(EventOwedRow).values([{"event_id": event.event_id, "topic": event.topic, "body": event.body, "state": "owed"} for event in events])
    # A conflict sets the key to itself, so the statement returns the row that holds the id, unchanged, beside a new one.
    held = await session.exec(
        statement.on_conflict_do_update(index_elements=["event_id"], set_={"event_id": statement.excluded.event_id}).returning(
            col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body), col(EventOwedRow.state)
        )
    )
    return [OwedEvent(event_id=row["event_id"], topic=row["topic"], body=row["body"]) for row in held.mappings() if row["state"] == "owed"]


async def mark_sent(session: AsyncSession, event_ids: Sequence[str]) -> None:
    """Mark the owed events ``event_ids`` sent; one sent, refused or pruned meanwhile is left as it is."""
    if not event_ids:
        return
    await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id).in_(list(event_ids)), col(EventOwedRow.state) == "owed")
        .values(state="sent", settled_at=func.now())
    )


async def mark_refused(session: AsyncSession, event_id: str, *, reason: str) -> bool:
    """Mark the owed event ``event_id`` refused for ``reason``; whether it was owed."""
    refused = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "owed")
        .values(state="refused", settled_at=func.now(), refusal=reason[:_MAX_REFUSAL_CHARS] or "refused")
        .returning(col(EventOwedRow.event_id))
    )
    return refused.first() is not None


async def owed_batch(session: AsyncSession, *, older_than_seconds: float, limit: int) -> list[OwedEvent]:
    """At most ``limit`` events owed for longer than ``older_than_seconds`` on the database's clock, oldest written first.

    Chosen by state alone: a row that commits after a later one is read on the next pass, never passed over by a cursor.
    """
    rows = await session.exec(
        select(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
        .where(col(EventOwedRow.state) == "owed", col(EventOwedRow.owed_at) <= func.now() - _seconds(older_than_seconds))
        .order_by(col(EventOwedRow.seq))
        .limit(limit)
    )
    return [OwedEvent(event_id=event_id, topic=topic, body=body) for event_id, topic, body in rows]


async def prune_sent(session: AsyncSession, *, older_than_days: float) -> int:
    """Delete the events sent more than ``older_than_days`` ago; how many."""
    pruned = await session.exec(
        delete(EventOwedRow)
        .where(col(EventOwedRow.state) == "sent", col(EventOwedRow.settled_at) < func.now() - _seconds(older_than_days * 86_400))
        .returning(col(EventOwedRow.event_id))
    )
    return len(pruned.all())


async def refused_page(session: AsyncSession, *, after: int | None, limit: int) -> RefusedPage:
    """The next ``limit`` refused events written after the one at ``seq`` ``after``, oldest written first."""
    statement = select(EventOwedRow).where(col(EventOwedRow.state) == "refused")
    if after is not None:
        statement = statement.where(col(EventOwedRow.seq) > after)
    rows = list(await session.exec(statement.order_by(col(EventOwedRow.seq)).limit(limit + 1)))
    page = rows[:limit]
    events = [RefusedEvent.model_validate(row.model_dump()) for row in page]
    return RefusedPage(events=events, next=events[-1].seq if len(rows) > limit and events else None)


async def ask_again(session: AsyncSession, event_id: str) -> OwedEvent | None:
    """Mark the refused event ``event_id`` owed again, owed from now; the event, or ``None`` when no refused row has the id."""
    owed = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "refused")
        .values(state="owed", settled_at=None, refusal=None, owed_at=func.now())
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = owed.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def end_refused(session: AsyncSession, event_id: str) -> OwedEvent | None:
    """Delete the refused event ``event_id``, which an operator will not ask for again; the event, or ``None`` when no
    refused row has the id."""
    ended = await session.exec(
        delete(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "refused")
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = ended.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def backlog(session: AsyncSession) -> Backlog:
    """How many events are owed, how long the oldest has been, and how many are refused, on the database's clock.

    Each count reads by the predicate of its own partial index.
    """
    owed = select(func.count(), func.extract("epoch", func.now() - func.min(col(EventOwedRow.owed_at)))).where(col(EventOwedRow.state) == "owed")
    refused = select(func.count()).where(col(EventOwedRow.state) == "refused").select_from(EventOwedRow)
    count, oldest = (await session.exec(owed.select_from(EventOwedRow))).one()
    return Backlog(owed=count, oldest_owed_seconds=max(float(oldest or 0), 0.0), refused=(await session.exec(refused)).one())
