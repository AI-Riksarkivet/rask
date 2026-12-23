"""The last outcome of each table's maintenance pass and what one last removed, a row of `rask.maintenance_outcomes`.

Maintenance writes it and the catalog answers it to whoever may describe the table, so it keeps no exception message,
which may carry a location, a key or a store's answer. The row goes with its table's row in `rask.governed_objects`.
"""

import re
import uuid as uuids
from datetime import datetime
from typing import Any, Final, Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, Text, Uuid, case, func, literal, null
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records.governed_objects import standing, written_while_it_stands


__all__ = [
    "RAISED_STEP",
    "READINGS_UNREAD",
    "WORKER_LOST",
    "DeclinedBy",
    "FailedStep",
    "OutcomeRow",
    "PassFailure",
    "PassOutcomeRecord",
    "PassRemoval",
    "RemovalRecord",
    "read_outcome",
    "record_outcome",
]

#: The step a pass failed at: one of a dataset's own, or `pass` for a pass that raised before every dataset had a result.
#: The table's CHECK holds the same set.
type FailedStep = Literal["open", "refs", "maintain", "auto_cleanup", "committed files", "pass"]
#: Why a pass that did not fail left a dataset of the table alone. The table's CHECK holds the same set.
type DeclinedBy = Literal[
    "manifest_flags",
    "invalid_ref",
    "nested_branch",
    "governed_elsewhere",
    "unauthenticated",
    "vending_not_direct",
    "unnamed",
    "unidentified",
    "vend_denied",
    "table_not_governed",
    "policy_interval",
    "history_fenced",
    "policy_changed",
]
#: The step of a pass that raised.
RAISED_STEP: Final = "pass"
#: The class recorded when the manifest rows naming the table, or its policy, could not be read.
READINGS_UNREAD: Final = "ReadingsUnread"
#: The class recorded when the worker died on every delivery of the pass's task, which leaves no exception to name.
WORKER_LOST: Final = "WorkerLost"
#: An exception class's name, dotted or not; anything else is kept as `Error`.
_CLASS_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}")


class PassFailure(BaseModel):
    """Where a pass failed and the class of what failed it."""

    model_config = ConfigDict(frozen=True)

    step: FailedStep
    error_class: str


class PassRemoval(BaseModel):
    """What a pass removed from a table and its branches: how many old versions, and the bytes freed."""

    model_config = ConfigDict(frozen=True)

    versions: int
    bytes: int


class RemovalRecord(PassRemoval):
    """The last removal a table's row holds."""

    at: datetime


class PassOutcomeRecord(BaseModel):
    """A table's last pass as its row holds it."""

    model_config = ConfigDict(frozen=True)

    attempted_at: datetime
    ok: bool
    failed_at: FailedStep | None = None
    error_class: str | None = None
    #: How many passes in a row have failed, this one included; 0 after a pass that did not.
    consecutive_failures: int = 0
    #: Why the pass left a dataset of the table alone; `None` when it maintained each, or failed.
    declined_by: DeclinedBy | None = None
    #: What the last pass that removed anything removed, which may be an earlier pass than this one; `None` when none has.
    last_removal: RemovalRecord | None = None


class OutcomeRow(SQLModel, table=True):
    """A table's last pass as the database keeps it."""

    __tablename__ = "maintenance_outcomes"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuids.UUID = RowField(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    attempted_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False))
    ok: bool = RowField(sa_column=Column(Boolean, nullable=False))
    failed_at: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    error_class: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    consecutive_failures: int = RowField(sa_column=Column(Integer, nullable=False))
    declined_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    removed_at: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    removed_versions: int | None = RowField(default=None, sa_column=Column(Integer, nullable=True))
    removed_bytes: int | None = RowField(default=None, sa_column=Column(BigInteger, nullable=True))


def _class_name(name: str) -> str:
    return name if _CLASS_NAME.fullmatch(name) else "Error"


async def record_outcome(
    session: AsyncSession, table_uuid: str, *, failure: PassFailure | None, declined_by: DeclinedBy | None, removed: PassRemoval | None
) -> bool:
    """Record a pass of the table `table_uuid` that ended now, on the database's clock.

    A failure counts one more than the row held; any other pass sets the count to 0. A pass that `removed` nothing leaves
    the last removal as it is.

    Returns:
        `False`, with nothing written, when the table's row is gone.
    """
    key = uuids.UUID(table_uuid)
    ok = failure is None
    step = None if failure is None else failure.step
    error_class = None if failure is None else _class_name(failure.error_class)
    failed_at = null() if step is None else literal(step, Text)
    named = null() if error_class is None else literal(error_class, Text)
    declined = null() if declined_by is None else literal(declined_by, Text)
    removal: dict[str, sa.ColumnElement[Any]] = {}
    if removed is not None:
        removal = {"removed_at": func.now(), "removed_versions": literal(removed.versions), "removed_bytes": literal(removed.bytes, BigInteger)}
    values = (literal(key, Uuid), func.now(), literal(ok, Boolean), failed_at, named, literal(0 if ok else 1), declined, *removal.values())
    rows = sa.select(*values).where(standing(key))
    columns = ["object_uuid", "attempted_at", "ok", "failed_at", "error_class", "consecutive_failures", "declined_by", *removal]
    statement = insert(OutcomeRow).from_select(columns, rows)
    upsert = statement.on_conflict_do_update(
        index_elements=["object_uuid"],
        set_={
            "attempted_at": statement.excluded.attempted_at,
            "ok": statement.excluded.ok,
            "failed_at": statement.excluded.failed_at,
            "error_class": statement.excluded.error_class,
            "consecutive_failures": case((statement.excluded.ok, literal(0)), else_=col(OutcomeRow.consecutive_failures) + 1),
            "declined_by": statement.excluded.declined_by,
            **{name: statement.excluded[name] for name in removal},
        },
    ).returning(col(OutcomeRow.object_uuid))
    return await written_while_it_stands(session, upsert)


async def read_outcome(session: AsyncSession, table_uuid: str) -> PassOutcomeRecord | None:
    """The last pass of the table `table_uuid`, `None` when none is recorded."""
    row = (await session.exec(select(OutcomeRow).where(col(OutcomeRow.object_uuid) == uuids.UUID(table_uuid)))).first()
    if row is None:
        return None
    removal = None if row.removed_at is None else {"at": row.removed_at, "versions": row.removed_versions, "bytes": row.removed_bytes}
    return PassOutcomeRecord.model_validate({**row.model_dump(exclude={"object_uuid"}), "last_removal": removal})
