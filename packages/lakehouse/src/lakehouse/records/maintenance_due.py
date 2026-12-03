"""Which tables need compacting or reindexing: maintenance's decision, a bring-your-own job's work list (ADR 0162).

Maintenance decides and does not rewrite (ADR 0155, ADR 0156 C4 and C6). Each table's pass writes, on the control root,
the table's record when a compaction or an index optimize is due on it, keyed by the table's uuid and carrying the counts
that made it due, the policy record that won and the jobs that do the work, and deletes it once the table is no longer
due. The catalog lists them on ``GET /management/v1/maintenance/due`` to the callers that may maintain each table.

A job is Lance's own (its maintenance skill, pinned in ``skills-lock.json``,
``references/operations.md``): ``{table, operation, options}``, one of ``compact`` and ``optimize_indices`` with only
the options the work needs, and the jobs are listed in the order they run. No record carries a ``cleanup``: version
reclamation is maintenance's own expiry, under the table's retention policy.

Written by maintenance alone, so a reader ignores a field a newer writer added. Every function is blocking IO.
"""

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from lakehouse.records import control_prefixes
from lakehouse.records.record_store import delete_record, get_record, put_record, record_key
from lakehouse.storage import stored_objects


if TYPE_CHECKING:
    from lakehouse.storage.options import StorageOptions


__all__ = [
    "DUE_PREFIX",
    "LEFT_BEHIND_BY_COMPACTION",
    "CompactJob",
    "CompactOptions",
    "CompactionDue",
    "DueRecord",
    "IndexDue",
    "MaintenanceJob",
    "OptimizeIndicesJob",
    "OptimizeIndicesOptions",
    "delete_due",
    "due_key",
    "due_record_names",
    "read_due_named",
    "write_due",
]


log = logging.getLogger(__name__)

DUE_PREFIX: Final = control_prefixes.MAINTENANCE_DUE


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


def due_key(table_uuid: str) -> str:
    """The key the due record of the table ``table_uuid`` is stored under on the control root."""
    return record_key(DUE_PREFIX, "table", table_uuid)


def _parsed(raw: dict[str, Any] | None) -> DueRecord | None:
    if raw is None:
        return None
    try:
        return DueRecord.model_validate(raw)
    except ValidationError:
        log.warning("maintenance_due_unreadable", extra={"table": raw.get("table")})
        return None


def write_due(control_root: str, storage_options: StorageOptions, record: DueRecord) -> None:
    """Write ``record`` as its table's due record, over whatever the table's last pass wrote."""
    put_record(control_root, storage_options, due_key(record.uuid), record=record.model_dump(mode="json"))


def delete_due(control_root: str, storage_options: StorageOptions, table_uuid: str) -> bool:
    """Remove the due record of the table ``table_uuid``; ``False`` when it held none."""
    return delete_record(control_root, storage_options, due_key(table_uuid))


def due_record_names(control_root: str, storage_options: StorageOptions) -> frozenset[str]:
    """The file name of every due record held now, reading none of them: what a pass may judge at its end."""
    listed = stored_objects.list_under(f"{control_root.rstrip('/')}/{DUE_PREFIX}", storage_options)
    names = (stored.path.rsplit("/", 1)[-1] for stored in listed)
    return frozenset(name for name in names if _is_a_record(name))


def read_due_named(control_root: str, storage_options: StorageOptions, name: str) -> DueRecord | None:
    """The due record held under the file name ``name`` (one :func:`due_record_names` listed), or ``None``."""
    return _parsed(get_record(control_root, storage_options, f"{DUE_PREFIX}/{name}", event="maintenance_due"))


def _is_a_record(name: str) -> bool:
    return name.startswith("table-") and name.endswith(".json")
