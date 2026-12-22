"""Decides whether a table needs a compaction or an index optimize, and keeps its due record (ADR 0162).

The record lists the jobs a user's own compute runs; nothing here compacts or indexes. Their order matters: a compaction
merges only fragments the same index segments cover, so the due indices are optimized first, then the table is
compacted, then the indices a compaction leaves behind are optimized.

The record is keyed by the table's uuid, so it survives a rename under the name the table had when it was judged.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import lance
from lance.optimize import Compaction, CompactionOptions
from pydantic import BaseModel

from lakehouse.compaction_gate import compaction_refusal
from lakehouse.lancekit.base_refs import key_uri, normalise, store_of
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.records.maintenance_due import (
    LEFT_BEHIND_BY_COMPACTION,
    CompactionDue,
    CompactJob,
    CompactOptions,
    DueRecord,
    IndexDue,
    MaintenanceJob,
    OptimizeIndicesJob,
    OptimizeIndicesOptions,
    delete_due,
    put_due,
)
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import MaintenanceStore, shared_lance_session
from maintenance.services.expiry import DueVerdict
from maintenance.services.index_health import optimize_due, segments_to_merge, user_indices
from maintenance.services.naming import TableIds, manifest_uuid
from maintenance.services.purge import manifest_rows_named, table_location


if TYPE_CHECKING:
    from lakehouse.database import Database


log = logging.getLogger(__name__)


def table_ids_of(root: str, storage_options: StorageOptions, *, segments: list[str]) -> TableIds | None:
    """The ids `root`'s `__manifest` holds of a table and each namespace above it, or `None` when it cannot be read."""
    rows = manifest_rows_named(root, storage_options, [segments[:depth] for depth in range(1, len(segments) + 1)])
    if rows is None:
        return None
    found = TableIds()
    _add_rows(found, root, rows)
    return found


def _add_rows(found: TableIds, root: str, rows: list[dict[str, Any]]) -> None:
    """Add each table's location and each namespace's uuid to `found`.

    A row holds the raw object key. The location is added with `%` escaped, as Lance opens it and a pass looks it up.
    """
    for row in rows:
        location = table_location(root, row)
        if location is not None and row.get("object_id"):
            found.by_location[normalise(key_uri(store_of(location), normalise(location)))] = str(row["object_id"])
        elif row.get("object_type") == "namespace" and row.get("object_id") and (uuid := manifest_uuid(row)) is not None:
            found.namespace_uuids[str(row["object_id"])] = uuid


class DueQuestion(BaseModel):
    """The table to judge, and what its policy says."""

    table: str
    uuid: str
    location: str
    #: The policy that governs the table, as a person reads it, or `None`.
    policy: str | None = None
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    #: The fragment size to plan the compaction for, or `None` for Lance's default.
    target_rows_per_fragment: int | None = None


def compaction_due(ds: lance.LanceDataset, question: DueQuestion, storage_options: StorageOptions) -> CompactionDue | None:
    """What Lance's planner would compact, or `None` when nothing is due or the table's layout refuses a compaction."""
    if not question.compact_enabled:
        return None
    if (refusal := compaction_refusal(ds, question.location, storage_options)) is not None:
        log.debug("maintenance_compaction_not_due_refused_layout", extra={"uri": question.location, "reason": refusal})
        return None
    options: CompactionOptions = {}
    if question.target_rows_per_fragment:
        options["target_rows_per_fragment"] = question.target_rows_per_fragment
    plan = Compaction.plan(ds, options)
    if not plan.tasks:
        return None
    return CompactionDue(
        fragments=len(ds.get_fragments()),
        candidate_fragments=sum(len(task.fragments) for task in plan.tasks),
        tasks=len(plan.tasks),
        target_rows_per_fragment=question.target_rows_per_fragment,
    )


def due_jobs(table: str, compaction: CompactionDue | None, indices: list[IndexDue]) -> tuple[list[IndexDue], list[MaintenanceJob]]:
    """The due ones of `indices`, and the jobs that clear what is due, in the order they must run.

    Indices that need the same number of segments merged share one job.
    """
    compaction_follows = compaction is not None
    due = [index for index in indices if optimize_due(index, compaction_follows=compaction_follows)]
    merges: dict[int | None, list[str]] = {}
    for index in due:
        merges.setdefault(segments_to_merge(index, compaction_follows=compaction_follows), []).append(index.name)
    jobs: list[MaintenanceJob] = [
        OptimizeIndicesJob(table=table, options=OptimizeIndicesOptions(index_names=names, num_indices_to_merge=merge))
        for merge, names in sorted(merges.items(), key=lambda entry: -1 if entry[0] is None else entry[0])
    ]
    if compaction is not None:
        jobs.append(CompactJob(table=table, options=CompactOptions(target_rows_per_fragment=compaction.target_rows_per_fragment)))
        if left_behind := [index.name for index in indices if index.index_type in LEFT_BEHIND_BY_COMPACTION]:
            jobs.append(OptimizeIndicesJob(table=table, options=OptimizeIndicesOptions(index_names=left_behind)))
    return due, jobs


def evaluate_due(
    question: DueQuestion, storage_options: StorageOptions, *, now: datetime, opened: Callable[[], lance.LanceDataset] | None = None
) -> DueRecord | None:
    """The table's due record, or `None` when nothing is due. It raises when the dataset cannot be read.

    Args:
        question: The table to judge.
        storage_options: The options to open it with.
        now: The time the record is stamped with.
        opened: Returns the dataset at its latest version, for a caller that already holds it.
    """
    ds = opened() if opened is not None else open_dataset(question.location, storage_options=storage_options.in_clear(), session=shared_lance_session())
    compaction = compaction_due(ds, question, storage_options)
    indices, jobs = due_jobs(question.table, compaction, user_indices(ds) if question.optimize_indices_enabled else [])
    if not jobs:
        return None
    return DueRecord(
        table=question.table,
        uuid=question.uuid,
        location=question.location,
        version=ds.version,
        compaction=compaction,
        indices=indices,
        jobs=jobs,
        policy=question.policy,
        evaluated_at=now,
    )


def refresh_due(
    question: DueQuestion,
    settings: MaintenanceStore,
    *,
    database: Database,
    now: datetime,
    opened: Callable[[], lance.LanceDataset] | None = None,
) -> DueVerdict:
    """Judge one table and write or delete its due record.

    It never raises: a failure leaves the record as it was. A table that ended meanwhile gets no record and is clear.
    """
    try:
        record = evaluate_due(question, settings.storage_options(), now=now, opened=opened)
        if record is None:
            database.write_blocking(partial(delete_due, table_uuid=question.uuid))
            return "clear"
        if not database.write_blocking(partial(put_due, record=record)):
            log.info("maintenance_due_table_ended", extra={"table": question.table, "uuid": question.uuid})
            return "clear"
    except Exception as exc:  # noqa: BLE001 — a failed evaluation must not fail the table's pass
        log.warning("maintenance_due_evaluation_failed", extra={"table": question.table, "uri": question.location, "error": f"{type(exc).__name__}: {exc}"})
        return "failed"
    return "due"
