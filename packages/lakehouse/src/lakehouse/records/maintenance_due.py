"""Which tables need compacting or reindexing, the work list a user's own job reads (`rask.maintenance_due`).

Maintenance measures each table and writes its row when work is due, with the jobs that do it, and deletes the row once
nothing is due. It runs none of those jobs itself (ADR 0155). A job has the shape of Lance's own maintenance jobs,
`{table, operation, options}`.
"""

import logging
import uuid as uuids
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Column, ForeignKey, Uuid, delete, literal
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records.governed_objects import standing, written_while_it_stands


__all__ = [
    "LEFT_BEHIND_BY_COMPACTION",
    "CompactJob",
    "CompactOptions",
    "CompactionDue",
    "DueRecord",
    "DueRow",
    "IndexDue",
    "MaintenanceJob",
    "OptimizeIndicesJob",
    "OptimizeIndicesOptions",
    "delete_due",
    "due_tables",
    "put_due",
    "read_due",
]


log = logging.getLogger(__name__)


class CompactionDue(BaseModel):
    """What made a table due for a compaction, from Lance's own planner."""

    model_config = ConfigDict(extra="ignore")

    fragments: int = Field(ge=0)
    #: The fragments `Compaction.plan` would rewrite, over `tasks` tasks.
    candidate_fragments: int = Field(ge=1)
    tasks: int = Field(ge=1)
    #: The fragment size the plan was made for, `None` for Lance's own.
    target_rows_per_fragment: int | None = None


class IndexDue(BaseModel):
    """An index that is due: it leaves rows uncovered, or has too many segments for a query or a compaction."""

    model_config = ConfigDict(extra="ignore")

    name: str
    #: The type as `describe_indices()` names it (`BTree`, `ZoneMap`, `IVF_FLAT`).
    index_type: str
    unindexed_rows: int = Field(ge=0)
    segments: int = Field(ge=0)


#: The index types that no longer cover the rows a compaction rewrote, until an `optimize_indices` after it. Measured on
#: pylance 15.0.0, except RTree, which Lance's maintenance guide names.
LEFT_BEHIND_BY_COMPACTION: Final = frozenset({"ZoneMap", "BloomFilter", "RTree", "Fm", "Json"})


def _absent_when_unset(value: object) -> bool:
    return value is None


class CompactOptions(BaseModel):
    """A `compact` job's options, by Lance's `CompactionOptions` names. An unset one is left out, so Lance's default applies."""

    model_config = ConfigDict(extra="forbid")

    #: The fragment size the table's maintenance policy sets.
    target_rows_per_fragment: int | None = Field(default=None, ge=1, exclude_if=_absent_when_unset)


class OptimizeIndicesOptions(BaseModel):
    """An `optimize_indices` job's options, by Lance's own keywords. An unset one is left out."""

    model_config = ConfigDict(extra="forbid")

    index_names: list[str] = Field(min_length=1)
    #: How many segments to merge. Set where an index has too many for a query, or where a compaction follows, since Lance
    #: merges only fragments that the same segments cover.
    num_indices_to_merge: int | None = Field(default=None, ge=0, exclude_if=_absent_when_unset)


class CompactJob(BaseModel):
    """Lance's `compact`."""

    model_config = ConfigDict(extra="forbid")

    #: The table's catalog id (`<warehouse>$<namespace>…$<table>`).
    table: str
    operation: Literal["compact"] = "compact"
    options: CompactOptions = Field(default_factory=CompactOptions)


class OptimizeIndicesJob(BaseModel):
    """Lance's `optimize_indices`."""

    model_config = ConfigDict(extra="forbid")

    #: The table's catalog id.
    table: str
    operation: Literal["optimize_indices"] = "optimize_indices"
    options: OptimizeIndicesOptions


type MaintenanceJob = Annotated[CompactJob | OptimizeIndicesJob, Field(discriminator="operation")]


class DueRecord(BaseModel):
    """One table's due work, as maintenance measured it at `version`."""

    model_config = ConfigDict(extra="ignore")

    #: The table's name when it was measured, for display. A later rename does not change it.
    table: str
    #: The table's uuid, which the record is keyed by.
    uuid: str
    location: str
    version: int = Field(ge=1)
    compaction: CompactionDue | None = None
    indices: list[IndexDue] = Field(default_factory=list)
    #: The jobs that clear what is due, in the order to run them.
    jobs: list[MaintenanceJob] = Field(default_factory=list)
    #: The id of the maintenance policy that applied, `None` when none matched.
    policy: str | None = None
    evaluated_at: datetime


class DueRow(SQLModel, table=True):
    """A table's due work. It is deleted with the table's row."""

    __tablename__ = "maintenance_due"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuids.UUID = RowField(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    due: dict[str, Any] = RowField(sa_column=Column(JSONB, nullable=False))


def _parsed(raw: dict[str, Any]) -> DueRecord | None:
    try:
        return DueRecord.model_validate(raw)
    except ValidationError:
        log.warning("maintenance_due_unreadable", extra={"table": raw.get("table")})
        return None


async def put_due(session: AsyncSession, record: DueRecord) -> bool:
    """Write the table's due row, over an earlier one; `False`, with nothing written, when the table's row is gone."""
    table_uuid = uuids.UUID(record.uuid)
    due = record.model_dump(mode="json")
    rows = select(literal(table_uuid, Uuid), literal(due, JSONB)).where(standing(table_uuid))
    statement = insert(DueRow).from_select(["object_uuid", "due"], rows)
    upsert = statement.on_conflict_do_update(index_elements=["object_uuid"], set_={"due": statement.excluded.due}).returning(col(DueRow.object_uuid))
    return await written_while_it_stands(session, upsert)


async def delete_due(session: AsyncSession, table_uuid: str) -> bool:
    """Remove a table's due row; `False` when it had none."""
    deleted = await session.exec(delete(DueRow).where(col(DueRow.object_uuid) == uuids.UUID(table_uuid)).returning(col(DueRow.object_uuid)))
    return deleted.first() is not None


async def due_tables(session: AsyncSession) -> list[str]:
    """The uuid of every table that has a due row, in uuid order."""
    held = await session.exec(select(col(DueRow.object_uuid)).order_by(col(DueRow.object_uuid)))
    return [str(table_uuid) for table_uuid in held.all()]


async def read_due(session: AsyncSession, table_uuids: Sequence[str]) -> dict[str, DueRecord]:
    """The due records of `table_uuids`, by uuid. A record that cannot be read is logged and left out."""
    held = await session.exec(select(DueRow).where(col(DueRow.object_uuid).in_([uuids.UUID(each) for each in table_uuids])))
    records = {str(row.object_uuid): _parsed(row.due) for row in held.all()}
    return {table_uuid: record for table_uuid, record in records.items() if record is not None}
