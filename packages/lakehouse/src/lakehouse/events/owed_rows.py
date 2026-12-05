"""The events owed the bus, rows of ``rask.events_owed`` in the catalog's database (ADR 0230 §7): the row, the body it
keeps, and the one write a service that does not relay makes.

The catalog writes its own events here and relays every row that stays owed. Maintenance writes its events here too, and
publishes none: its role holds INSERT on the table and nothing else (ADR 0230 §9), so it cannot read, settle or delete a
row, and the catalog's relay is the only publisher. Each row carries the signed envelope exactly as the bus will carry
it, so the relay sends it verbatim and verifies who signed it before it does: nothing that can insert a row can make it a
signed event.
"""

import json
import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import BigInteger, Column, DateTime, Identity, Text, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlmodel import Field, SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.events.cloud_events import CloudEvent


__all__ = ["EventOwedRow", "EventState", "EventTopic", "owe_event", "owed_body"]


#: The lane a row is published on: the control topic, or the lineage topic the relay's settings name.
type EventTopic = Literal["control", "lineage"]

#: Where a row stands: written before the change it announces (``intended``), waiting for the bus (``owed``), taken by it
#: (``sent``), or kept with the reason the bus or the relay could never take it (``refused``).
type EventState = Literal["intended", "owed", "sent", "refused"]


class EventOwedRow(SQLModel, table=True):
    """One event owed the bus (ADR 0230 §7), relayed until the bus takes it. Its ``body`` is the signed envelope exactly as
    it is published."""

    __tablename__ = "events_owed"
    __table_args__ = ({"schema": SCHEMA},)

    event_id: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The order rows were written in, which the relay reads them by; assigned by the database.
    seq: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(always=True), nullable=False))
    topic: EventTopic = Field(sa_column=Column(Text, nullable=False))
    body: str = Field(sa_column=Column(Text, nullable=False))
    state: EventState = Field(sa_column=Column(Text, nullable=False))
    #: The events one door wrote for one change it has still to make.
    filing: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: What a judge reads to tell whether an ``intended`` change landed.
    evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    #: When the row became owed: when it was written, or when a refused row was asked for again.
    owed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    settled_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    refusal: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


def owed_body(envelope: CloudEvent) -> str:
    """``envelope`` as a row keeps it: the JSON the bus carries, with the trace it was written under."""
    return json.dumps(envelope.as_wire())


async def owe_event(session: AsyncSession, envelope: CloudEvent, *, topic: EventTopic) -> None:
    """Write ``envelope`` owed on ``topic`` in ``session``'s transaction, for the catalog's relay to publish.

    An id a row already holds keeps that row: a write under it changes nothing. The statement reads nothing back, so a
    role that may only insert can make it.
    """
    statement = insert(EventOwedRow).values(event_id=envelope.id, topic=topic, body=owed_body(envelope), state="owed")
    await session.exec(statement.on_conflict_do_nothing())
