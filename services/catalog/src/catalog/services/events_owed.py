"""The events the catalog owes the bus, rows of ``rask.events_owed`` (ADR 0230 §7): the one seam that writes, settles,
reads and prunes them.

A change whose own record is a row of the catalog's database writes its event in the same transaction (:func:`owe`), so
the change and its event commit together or not at all; a change made in OpenFGA or the object store writes its event in
a transaction of its own right after it. Each row carries the signed envelope exactly as it is published, and one event
id is one row: a write under an id a row already holds keeps that row and answers what it holds. After its transaction
commits a door publishes the row and marks it sent (:func:`mark_sent`); the commit reconcile reads or writes the row of an
event it announces again by its state (:func:`hold`); the relay publishes what stays owed, in the
order the rows were written (:func:`owed_batch`), and keeps a row the bus can never take, refused with its reason
(:func:`mark_refused`), until an operator asks for it again (:func:`ask_again`) or ends it (:func:`end_refused`). The relay reads by state, never by a
cursor, so a row that commits after a later one is not passed over.

A door whose change is made in OpenFGA or the object store writes the events it will announce ``intended`` before the
change (:func:`intend`), each with the filing it belongs to and the evidence its judge reads, and marks each owed once
the change is made (:func:`mark_owed`). What a door that died left ``intended`` is judged past its lease
(:func:`filings_past_lease`), and each event is marked owed where its change landed (:func:`mark_filing_owed`) or deleted
where it did not (:func:`delete_filing`).

Every function runs in the session its caller's one transaction holds, and none calls the bus: no transaction is held
across a publish.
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
    "withdraw",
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


class FiledEvent(BaseModel):
    """An event a door wrote ``intended`` before its change: the event, its filing, the evidence its judge reads, and how
    long ago it was written on the database's clock."""

    model_config = ConfigDict(frozen=True)

    event: OwedEvent
    filing: UUID
    evidence: dict[str, Any]
    age_seconds: float
    owed_at: datetime


class FilingCursor(BaseModel):
    """Where a pass over the filings past their lease resumes: past the filing written at ``owed_at`` with id ``filing``."""

    model_config = ConfigDict(frozen=True)

    owed_at: datetime
    filing: UUID


class Backlog(BaseModel):
    """What the catalog owes the bus now: the rows owed, how long the oldest has been owed, the rows refused, and how
    long the oldest event written before its change has waited for it."""

    model_config = ConfigDict(frozen=True)

    owed: int = Field(ge=0)
    oldest_owed_seconds: float = Field(ge=0)
    refused: int = Field(ge=0)
    oldest_intended_seconds: float = Field(ge=0)


def _seconds(seconds: float) -> ColumnElement[timedelta]:
    """``seconds`` as a Postgres interval the server compares its own clock against."""
    return literal(timedelta(seconds=seconds), Interval())


async def owe(session: AsyncSession, events: Sequence[OwedEvent]) -> list[OwedEvent]:
    """Write ``events`` owed in ``session``'s transaction; the rows of their ids still owed, each as the row holds it.

    An event whose id a row already holds keeps that row, whichever door, judge or retry wrote it first: the answer is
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


class HeldEvent(BaseModel):
    """The row an event id names, as :func:`hold` found or wrote it: the event it holds, its state, and whether this write
    made it."""

    model_config = ConfigDict(frozen=True)

    event: OwedEvent
    state: EventState
    written: bool


async def hold(session: AsyncSession, event: OwedEvent) -> HeldEvent:
    """The row of ``event``'s id in ``session``'s transaction: written owed where none stands, else the row that stands,
    unchanged, whatever its state. Two writers of one id at once are decided by the key: the second waits on the first's
    row and answers it as standing."""
    statement = insert(EventOwedRow).values(event_id=event.event_id, topic=event.topic, body=event.body, state="owed")
    # A conflict sets the key to itself, so the row that holds the id is returned unchanged; a tuple the statement inserted
    # has no deleting transaction yet (`xmax` 0), which tells it from one it found.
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


async def withdraw(session: AsyncSession, event_id: str) -> bool:
    """Delete the event ``event_id`` while it is still owed, the change it announces having been taken back before the
    relay's grace let anyone publish it; whether it was. ``False`` where it was published already, or never owed."""
    withdrawn = await session.exec(
        delete(EventOwedRow).where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "owed").returning(col(EventOwedRow.event_id))
    )
    return withdrawn.first() is not None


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


async def intend(session: AsyncSession, filing: UUID, events: Sequence[tuple[OwedEvent, dict[str, Any]]]) -> None:
    """Write ``events`` ``intended`` in ``session``'s transaction, each of ``filing`` with the evidence beside it.

    An event whose id a row still ``intended`` holds (an earlier request filed the same change within its lease) becomes
    this filing's: its filing, its evidence and its body are this door's, and it is owed from now, so its lease is this
    door's and the relay judges it on this door's clock. Whichever door makes the change marks the one row owed by its id.
    One whose id a row owed, sent or refused holds keeps that row, which goes out, or went out, already.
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
    """Mark the ``intended`` event ``event_id`` owed from now, as it was filed or holding ``body``: the event as the door
    that made its change sends it, under the id it was filed with. ``None`` where no intended row has the id (another
    filing's door or the relay settled it, or nothing was filed)."""
    owed = await session.exec(
        update(EventOwedRow)
        .where(col(EventOwedRow.event_id) == event_id, col(EventOwedRow.state) == "intended")
        .values(state="owed", owed_at=func.now(), **({} if body is None else {"body": body}))
        .returning(col(EventOwedRow.event_id), col(EventOwedRow.topic), col(EventOwedRow.body))
    )
    row = owed.mappings().first()
    return None if row is None else OwedEvent.model_validate(dict(row))


async def mark_filing_owed(session: AsyncSession, filing: UUID, event_ids: Sequence[str]) -> list[OwedEvent]:
    """Mark the events ``event_ids`` of ``filing`` still ``intended`` owed from now, each holding what it was filed with."""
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
    """Delete the events of ``filing`` still ``intended``, or only those of ``event_ids``; how many."""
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
    """The ``intended`` events of at most ``limit`` filings whose oldest event was written more than ``lease_seconds`` ago
    on the database's clock, oldest filing first, from past ``after``: what doors that stopped left to judge. A filing is
    read whole, and a pass that resumes past the filings it left reaches the ones behind them."""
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
    """The ``intended`` events filed on the object ``target`` (their evidence's ``target``), oldest written first."""
    return (await filed_on_each(session, [target])).get(target, [])


async def filed_on_each(session: AsyncSession, targets: Collection[str]) -> dict[str, list[FiledEvent]]:
    """The ``intended`` events filed on each object of ``targets`` (their evidence's ``target``), by target, each oldest
    written first; one statement."""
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
    """How many events are owed, how long the oldest has been, how many are refused, and how long the oldest event written
    before its change has waited, on the database's clock.

    Each count reads by the predicate of its own partial index.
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
