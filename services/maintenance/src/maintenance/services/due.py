"""Whether a table needs compacting or reindexing: maintenance's decision, written as the table's due record (ADR 0162).

Read-only over the dataset. A compaction is due when the winning policy leaves it enabled, the layout passes the
compaction gate (:func:`lakehouse.lancekit.features.describe_compaction_unsupported_flags`, fed the three base
readings exactly as a rewrite would be judged), and Lance's own planner has a task under the policy's fragment size.
An index optimize is due when the policy leaves it enabled and an index has unindexed rows, too many segments, or more
than one segment before a compaction (:mod:`maintenance.services.index_health`). Due on either writes the record, the
table's row of ``rask.maintenance_due``; due on neither deletes it.

THE RECORD LISTS LANCE'S OWN JOBS IN THE ORDER LANCE NEEDS (Lance's own maintenance skill,
``references/operations.md``): the due indices' ``optimize_indices`` first, since a compaction merges only fragments the
same index segments cover, then the ``compact``, then an ``optimize_indices`` of each index a compaction leaves behind
(:data:`lakehouse.records.maintenance_due.LEFT_BEHIND_BY_COMPACTION`). Measured on pylance 15.0.0 (2026-12-03): 3,200
indexed rows in 32 fragments and 800 unindexed in 8 compact to 1 fragment in that order, and to 2 with the compaction
first, which ``lance_docs/lance/guide/indexing.md`` § Compaction and Rebuilding advises.

THE TABLE COMES FROM THE CATALOG'S ``__manifest`` ROWS, never from the directory name, and its record is keyed by the
table's uuid ([[LH-523]]): a rename keeps the record, and the name it carries is the one the table had when it was
evaluated. A dataset no manifest row names — unregistered, trashed, dropped — gets no record.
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
from lakehouse.lancekit.base_refs import normalise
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
from maintenance.services.purge import manifest_rows, manifest_rows_named, table_location


if TYPE_CHECKING:
    from lakehouse.database import Database


log = logging.getLogger(__name__)


def table_ids(roots: set[str], storage_options: StorageOptions) -> TableIds:
    """Every table each root's ``__manifest`` names, by location, and every namespace's uuid. A root that cannot be read
    leaves the answer incomplete."""
    found = TableIds()
    for root in sorted(roots):
        rows = manifest_rows(root, storage_options)
        if rows is None:
            found.complete = False
            continue
        _add_rows(found, root, rows)
    return found


def table_ids_of(root: str, storage_options: StorageOptions, *, segments: list[str]) -> TableIds | None:
    """What ``root``'s ``__manifest`` holds of the table ``segments`` names and of each namespace above it, read by their
    ids (:func:`maintenance.services.purge.manifest_rows_named`), or ``None`` when it cannot be read: what one table's
    pass names its datasets and finds its policy's owners by."""
    rows = manifest_rows_named(root, storage_options, [segments[:depth] for depth in range(1, len(segments) + 1)])
    if rows is None:
        return None
    found = TableIds()
    _add_rows(found, root, rows)
    return found


def _add_rows(found: TableIds, root: str, rows: list[dict[str, Any]]) -> None:
    """Add each table row's location and each namespace row's uuid, as ``root``'s ``__manifest`` holds them, to ``found``."""
    for row in rows:
        location = table_location(root, row)
        if location is not None and row.get("object_id"):
            found.by_location[normalise(location)] = str(row["object_id"])
        elif row.get("object_type") == "namespace" and row.get("object_id") and (uuid := manifest_uuid(row)) is not None:
            found.namespace_uuids[str(row["object_id"])] = uuid


class DueQuestion(BaseModel):
    """One table's due evaluation: where it is, and what governs it."""

    table: str
    uuid: str
    location: str
    #: Which policy record won, as a person reads it, ``None`` when none matched.
    policy: str | None = None
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    #: The fragment size the compaction plan is made for, ``None`` for Lance's own.
    target_rows_per_fragment: int | None = None


def compaction_due(ds: lance.LanceDataset, question: DueQuestion, storage_options: StorageOptions) -> CompactionDue | None:
    """What Lance's own planner would rewrite under the policy's fragment size, or ``None`` when nothing is due."""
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
    """The indices an optimize is due on and the jobs that clear what is due on ``table``, in the order they run.

    ``indices`` is every user index the policy lets maintenance name (none when it disables index optimization). One
    ``optimize_indices`` runs for each distinct segment merge the due indices need, before the ``compact``; after it, one
    names each index a compaction leaves behind.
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
    """The table's due record as of now, or ``None`` when neither a compaction nor an index optimize is due. Raises when
    the dataset cannot be read. ``opened`` answers a handle the caller already holds on the dataset as it now stands."""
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
    """Evaluate one table and write or delete its due row. Never raises: a failure leaves the row as it was. A table whose
    row in ``rask.governed_objects`` ended during the evaluation is written no due row, and is clear."""
    try:
        record = evaluate_due(question, settings.storage_options(), now=now, opened=opened)
        if record is None:
            database.write_blocking(partial(delete_due, table_uuid=question.uuid))
            return "clear"
        if not database.write_blocking(partial(put_due, record=record)):
            log.info("maintenance_due_table_ended", extra={"table": question.table, "uuid": question.uuid})
            return "clear"
    except Exception as exc:  # noqa: BLE001 — one table's evaluation must not cost the tick
        log.warning("maintenance_due_evaluation_failed", extra={"table": question.table, "uri": question.location, "error": f"{type(exc).__name__}: {exc}"})
        return "failed"
    return "due"
