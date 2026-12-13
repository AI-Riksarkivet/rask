"""The last outcome of each table's maintenance pass, a row of ``rask.maintenance_outcomes`` (revision 0036).

Maintenance writes it at the end of every pass that ran on a table's datasets, under its own role (ADR 0230 §9): when it
ran, whether it failed, and, for a failure, the step that failed, the exception's class and how many passes in a row have
failed. The catalog reads it at the table's tasks door (``GET /management/v1/table/{id}/tasks``), so a table's owner
learns that maintenance keeps failing on their table without reading maintenance's log.

It keeps no exception message: a message may carry a location, a key or a store's answer, and the door answers whoever
may describe the table. The class names what failed, the step where, and the log line of the pass
(``maintenance_dataset_outcome``, ``maintenance_task_retried``) carries the cause for the operator.

A row under its table's row in ``rask.governed_objects``, so the table's ending deletes it, and a write racing that
ending writes nothing (`governed_objects.written_while_it_stands`).
"""

import re
import uuid as uuids
from datetime import datetime
from typing import Final, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, Text, Uuid, case, func, literal, null
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records.governed_objects import standing, written_while_it_stands


__all__ = ["RAISED_STEP", "READINGS_UNREAD", "FailedStep", "OutcomeRow", "PassFailure", "PassOutcomeRecord", "read_outcome", "record_outcome"]

#: The step a pass fails at: one of a dataset's own (where its result says it failed), or the pass as a whole, which
#: raised before every dataset had a result. A closed set, held by the table's CHECK as well.
type FailedStep = Literal["open", "refs", "maintain", "auto_cleanup", "committed files", "pass"]
#: The step of a pass that raised.
RAISED_STEP: Final = "pass"
#: The class a pass names its failure by when what governs its table could not be read, which it reads as no decision
#: rather than raising (`maintenance.services.table_pass.read_for`): the manifest rows naming the table, or its policy.
READINGS_UNREAD: Final = "ReadingsUnread"
#: An exception class's name as Python spells one, a dotted path at most: anything else is kept as ``Error``.
_CLASS_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}")


class PassFailure(BaseModel):
    """Where a pass failed and the class of what failed it."""

    model_config = ConfigDict(frozen=True)

    step: FailedStep
    error_class: str


class PassOutcomeRecord(BaseModel):
    """A table's last pass as its row holds it."""

    model_config = ConfigDict(frozen=True)

    attempted_at: datetime
    ok: bool
    failed_at: FailedStep | None = None
    error_class: str | None = None
    #: How many passes in a row have failed, this one included; 0 after a pass that did not.
    consecutive_failures: int = 0


class OutcomeRow(SQLModel, table=True):
    """A table's last pass, shaped as revision 0036 creates it."""

    __tablename__ = "maintenance_outcomes"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuids.UUID = RowField(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    attempted_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False))
    ok: bool = RowField(sa_column=Column(Boolean, nullable=False))
    failed_at: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    error_class: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    consecutive_failures: int = RowField(sa_column=Column(Integer, nullable=False))


def _class_name(name: str) -> str:
    return name if _CLASS_NAME.fullmatch(name) else "Error"


async def record_outcome(session: AsyncSession, table_uuid: str, *, failure: PassFailure | None) -> bool:
    """Record a pass of the table ``table_uuid`` that ended now, failed by ``failure`` or not; ``False`` when the table has
    no row any more, whose ending a write must not outlive, and nothing is written.

    One statement, on the database's clock: a failure counts one more than the row held before it, a pass that did not
    fail counts none.
    """
    key = uuids.UUID(table_uuid)
    ok = failure is None
    step = None if failure is None else failure.step
    error_class = None if failure is None else _class_name(failure.error_class)
    failed_at = null() if step is None else literal(step, Text)
    named = null() if error_class is None else literal(error_class, Text)
    rows = sa.select(literal(key, Uuid), func.now(), literal(ok, Boolean), failed_at, named, literal(0 if ok else 1)).where(standing(key))
    statement = insert(OutcomeRow).from_select(["object_uuid", "attempted_at", "ok", "failed_at", "error_class", "consecutive_failures"], rows)
    upsert = statement.on_conflict_do_update(
        index_elements=["object_uuid"],
        set_={
            "attempted_at": statement.excluded.attempted_at,
            "ok": statement.excluded.ok,
            "failed_at": statement.excluded.failed_at,
            "error_class": statement.excluded.error_class,
            "consecutive_failures": case((statement.excluded.ok, literal(0)), else_=col(OutcomeRow.consecutive_failures) + 1),
        },
    ).returning(col(OutcomeRow.object_uuid))
    return await written_while_it_stands(session, upsert)


async def read_outcome(session: AsyncSession, table_uuid: str) -> PassOutcomeRecord | None:
    """The last pass of the table ``table_uuid``, ``None`` when no pass ran on it since its row was written."""
    row = (await session.exec(select(OutcomeRow).where(col(OutcomeRow.object_uuid) == uuids.UUID(table_uuid)))).first()
    if row is None:
        return None
    return PassOutcomeRecord.model_validate(row.model_dump(exclude={"object_uuid"}))
