"""The events that wait to be published, as rows of `rask.events_owed` in the catalog's database.

The catalog publishes every row. Maintenance's database role may only insert here. The catalog checks the signature of
each event before it sends it, so inserting a row does not make an event genuine.
"""

import json
import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import BigInteger, Column, DateTime, Identity, Index, Text, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlmodel import Field, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.events.cloud_events import CloudEvent


__all__ = ["EventOwedRow", "EventState", "EventTopic", "owe_event", "owed_body"]


#: Which topic an event is published on.
type EventTopic = Literal["control", "lineage"]

#: `intended`: written before the change it announces. `owed`: waits to be published. `sent`: published. `refused`: can
#: never be published, and kept with the reason.
type EventState = Literal["intended", "owed", "sent", "refused"]


class EventOwedRow(SQLModel, table=True):
    """One event to publish. `body` is the signed envelope exactly as it is sent."""

    __tablename__ = "events_owed"
    __table_args__ = (
        Index("events_owed_owed", "seq", postgresql_where=text("state = 'owed'")),
        Index("events_owed_intended", "owed_at", postgresql_where=text("state = 'intended'")),
        Index("events_owed_refused", "seq", postgresql_where=text("state = 'refused'")),
        Index("events_owed_sent", "settled_at", postgresql_where=text("state = 'sent'")),
        {"schema": SCHEMA},
    )

    event_id: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The order the events are published in, assigned by the database.
    seq: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(always=True), nullable=False))
    topic: EventTopic = Field(sa_column=Column(Text, nullable=False))
    body: str = Field(sa_column=Column(Text, nullable=False))
    state: EventState = Field(sa_column=Column(Text, nullable=False))
    #: Shared by the events that one request wrote for one change.
    filing: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: From which a reader can tell whether an `intended` change was made.
    evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    #: When the row was written, or when a refused row was asked for again.
    owed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    settled_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    refusal: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


def owed_body(envelope: CloudEvent) -> str:
    """The envelope as the JSON the bus carries."""
    return json.dumps(envelope.as_wire())


async def owe_event(session: AsyncSession, envelope: CloudEvent, *, topic: EventTopic) -> None:
    """Write an event for the catalog to publish, in the caller's transaction.

    An event whose id is already there is not written again. The statement must return nothing, since maintenance's role
    may not read the table.
    """
    statement = insert(EventOwedRow).values(event_id=envelope.id, topic=topic, body=owed_body(envelope), state="owed")
    await session.exec(statement.on_conflict_do_nothing())
