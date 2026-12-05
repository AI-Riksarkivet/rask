"""Which tables need compacting or reindexing: maintenance's decision, a bring-your-own job's work list (ADR 0162).

Maintenance decides and does not rewrite (ADR 0155, ADR 0156 C4 and C6). Each table's pass writes the table's row of
``rask.maintenance_due`` when a compaction or an index optimize is due on it, keyed by the table's uuid and carrying the
counts that made it due, the policy record that won and the jobs that do the work, and deletes it once the table is no
longer due. The row is a child of the table's row in ``rask.governed_objects``, so the table's ending deletes it. The
catalog lists the rows on ``GET /management/v1/maintenance/due`` to the callers that may maintain each table.

A job is Lance's own (its maintenance skill, pinned in ``skills-lock.json``,
``references/operations.md``): ``{table, operation, options}``, one of ``compact`` and ``optimize_indices`` with only
the options the work needs, and the jobs are listed in the order they run. No record carries a ``cleanup``: version
reclamation is maintenance's own expiry, under the table's retention policy.

Written by maintenance alone, under its own role (ADR 0230 §9), so a reader ignores a field a newer writer added.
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
    """What made a table due for a compaction: Lance's own planner, run under the winning policy's fragment size."""

    model_config = ConfigDict(extra="ignore")

    fragments: int = Field(ge=0)
    #: The fragments ``Compaction.plan`` would rewrite, over ``tasks`` tasks.
    candidate_fragments: int = Field(ge=1)
    tasks: int = Field(ge=1)
    #: The size the plan was made for, ``None`` for Lance's own.
    target_rows_per_fragment: int | None = None


class IndexDue(BaseModel):
    """One index an optimize is due on: rows it does not cover, or more segments than a query should fan out over or a
    compaction can merge across."""

    model_config = ConfigDict(extra="ignore")

    name: str
    #: The index's type as ``describe_indices()`` names it (``BTree``, ``ZoneMap``, ``IVF_FLAT``).
    index_type: str
    unindexed_rows: int = Field(ge=0)
    segments: int = Field(ge=0)


#: The index types a compaction leaves uncovering every row it rewrote, which an ``optimize_indices`` after it covers
#: again (the skill's ``references/operations.md``). Measured on pylance 15.0.0 (2026-12-03): a compaction of 20 fragments
#: left a ZoneMap, a BloomFilter and an Fm index each uncovering all 2,000 rows, and a BTree, an Inverted and an NGram
#: index covering them; an RTree, which needs a geometry column, is the skill's and unmeasured here.
LEFT_BEHIND_BY_COMPACTION: Final = frozenset({"ZoneMap", "BloomFilter", "RTree", "Fm"})


def _absent_when_unset(value: object) -> bool:
    return value is None


class CompactOptions(BaseModel):
    """A ``compact`` job's options, Lance's ``CompactionOptions`` names; an unset one is absent, so Lance's own applies."""

    model_config = ConfigDict(extra="forbid")

    #: The size the winning maintenance policy set (``lakehouse.records.maintenance_policies``).
    target_rows_per_fragment: int | None = Field(default=None, ge=1, exclude_if=_absent_when_unset)


class OptimizeIndicesOptions(BaseModel):
    """An ``optimize_indices`` job's options, ``optimize_indices``' own keywords; an unset one is absent."""

    model_config = ConfigDict(extra="forbid")

    index_names: list[str] = Field(min_length=1)
    #: How many segments to merge: set to an index's segment count where its segments are more than a query should fan
    #: out over, or where a compaction follows, since Lance merges only fragments the same segments cover.
    num_indices_to_merge: int | None = Field(default=None, ge=0, exclude_if=_absent_when_unset)


class CompactJob(BaseModel):
    """Lance's ``compact``, a ``ReserveFragments`` and a ``Rewrite`` committed through ``version/create``."""

    model_config = ConfigDict(extra="forbid")

    #: The table's catalog id (``<warehouse>$<namespace>…$<table>``), which a backend opens through the namespace.
    table: str
    operation: Literal["compact"] = "compact"
    options: CompactOptions = Field(default_factory=CompactOptions)


class OptimizeIndicesJob(BaseModel):
    """Lance's ``optimize_indices``, a ``CreateIndex`` committed through ``version/create``."""

    model_config = ConfigDict(extra="forbid")

    #: The table's catalog id, as :attr:`CompactJob.table`.
    table: str
    operation: Literal["optimize_indices"] = "optimize_indices"
    options: OptimizeIndicesOptions


type MaintenanceJob = Annotated[CompactJob | OptimizeIndicesJob, Field(discriminator="operation")]


class DueRecord(BaseModel):
    """One table's due work, as maintenance measured it at ``version``."""

    model_config = ConfigDict(extra="ignore")

    #: The table's name as the catalog's ``__manifest`` named it when it was evaluated, for display.
    table: str
    #: The table's uuid, which the record is keyed by (ADR 0173 §8): a rename keeps the record with the table.
    uuid: str
    location: str
    version: int = Field(ge=1)
    compaction: CompactionDue | None = None
    indices: list[IndexDue] = Field(default_factory=list)
    #: The jobs that clear what is due, in the order they run.
    jobs: list[MaintenanceJob] = Field(default_factory=list)
    #: The id of the policy record that governed the evaluation, ``None`` when none matched.
    policy: str | None = None
    evaluated_at: datetime


class DueRow(SQLModel, table=True):
    """A table's due work, shaped as revision 0022 creates it."""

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
    """Write ``record`` as its table's due row, over whatever the table's last pass wrote; ``False`` when the table has
    no row any more, whose ending a write must not outlive, and nothing is written."""
    table_uuid = uuids.UUID(record.uuid)
    due = record.model_dump(mode="json")
    rows = select(literal(table_uuid, Uuid), literal(due, JSONB)).where(standing(table_uuid))
    statement = insert(DueRow).from_select(["object_uuid", "due"], rows)
    upsert = statement.on_conflict_do_update(index_elements=["object_uuid"], set_={"due": statement.excluded.due}).returning(col(DueRow.object_uuid))
    return await written_while_it_stands(session, upsert)


async def delete_due(session: AsyncSession, table_uuid: str) -> bool:
    """Remove the due row of the table ``table_uuid``; ``False`` when it held none."""
    deleted = await session.exec(delete(DueRow).where(col(DueRow.object_uuid) == uuids.UUID(table_uuid)).returning(col(DueRow.object_uuid)))
    return deleted.first() is not None


async def due_tables(session: AsyncSession) -> list[str]:
    """The uuid of every table holding a due row, in the order of the rows' keys, reading none of the records."""
    held = await session.exec(select(col(DueRow.object_uuid)).order_by(col(DueRow.object_uuid)))
    return [str(table_uuid) for table_uuid in held.all()]


async def read_due(session: AsyncSession, table_uuids: Sequence[str]) -> dict[str, DueRecord]:
    """The due record of each of ``table_uuids`` that holds a readable one, by its table's uuid."""
    held = await session.exec(select(DueRow).where(col(DueRow.object_uuid).in_([uuids.UUID(each) for each in table_uuids])))
    records = {str(row.object_uuid): _parsed(row.due) for row in held.all()}
    return {table_uuid: record for table_uuid, record in records.items() if record is not None}
