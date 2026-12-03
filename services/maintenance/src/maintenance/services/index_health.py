"""What a dataset's indices cover, read off its manifest: the evidence of which ones an optimize is due on.

Read-only. Maintenance builds and optimizes no index (ADR 0156 C6); it names the ones a bring-your-own job should
optimize, on the table's due record (:mod:`lakehouse.records.maintenance_due`, :mod:`maintenance.services.due`).

READ OFF THE MANIFEST ALONE ([[LH-575]]). ``describe_indices()`` lists each index's segments with the fragments each
covers, and each fragment's live rows are its physical rows less the deletions its manifest entry records; neither
reads an object. Measured on pylance 13.0.0, the rows left unindexed and the segment count read this way equal
``stats.index_stats``' ``num_unindexed_rows`` and ``num_indices`` on a covering BTREE, a BTREE after an append, one
whose unindexed fragment lost rows to a delete, an IVF_FLAT after five plain optimizes and one after an append beside
them. ``index_stats`` is asked nothing: it reads the
index's own files under ``_indices/``, which maintenance's store session is granted no read on, since they hold the
table's values; it panics on a JSON index (``lance-index/src/scalar/json.rs:95``, a ``todo!()``); and with two segments
covering one fragment it commits index migrations, then crashes the process (measured on #796's work, 2026-11-12).
"""

from typing import Final

import lance

from lakehouse.records.maintenance_due import IndexDue


#: Segments tolerated before an optimize is due on an index no compaction waits for. One is the steady state after an
#: optimize that appended rather than merged; a handful is where query fan-out starts to show.
MAX_SEGMENTS: Final = 4


def _live_rows(fragment: lance.LanceFragment) -> int:
    """The rows ``fragment`` holds, as its manifest entry records them: its physical rows less the ones it deleted."""
    deleted = fragment.metadata.deletion_file.num_deleted_rows if fragment.metadata.deletion_file is not None else 0
    return fragment.metadata.physical_rows - (deleted or 0)


def user_indices(ds: lance.LanceDataset) -> list[IndexDue]:
    """Every user index of ``ds`` with the live rows it leaves uncovered and its segment count, in name order. A system
    index (``__``-named) is the table's own and never listed.

    A describe that fails raises: it says nothing about the indices, and read as "none" it deleted the table's due record
    (:func:`maintenance.services.due.refresh_due` keeps the record and the pass asks again).
    """
    described = list(ds.describe_indices())
    live = {fragment.fragment_id: _live_rows(fragment) for fragment in ds.get_fragments()}
    read: list[IndexDue] = []
    for index in described:
        if not index.name or index.name.startswith("__"):
            continue
        covered = {fragment_id for segment in index.segments for fragment_id in segment.fragment_ids}
        unindexed_rows = sum(rows for fragment_id, rows in live.items() if fragment_id not in covered)
        read.append(IndexDue(name=index.name, index_type=index.index_type, unindexed_rows=unindexed_rows, segments=len(index.segments)))
    return sorted(read, key=lambda index: index.name)


def segments_to_merge(index: IndexDue, *, compaction_follows: bool) -> int | None:
    """The ``num_indices_to_merge`` an optimize of ``index`` passes, or ``None`` when covering its unindexed rows is all
    it needs: its segment count where it holds more than :data:`MAX_SEGMENTS` (a plain ``optimize_indices()`` appends a segment
    to a vector index each round rather than merging, measured on pylance 13.0.0, IVF_FLAT one more per round while BTREE
    and INVERTED stay at 1), or more than one where a compaction follows, which merges only fragments the same segments
    cover (measured on pylance 15.0.0: an IVF_FLAT in 2 segments kept a compaction at 2 fragments, and 1 once merged)."""
    if index.segments > MAX_SEGMENTS or (compaction_follows and index.segments > 1):
        return index.segments
    return None


def optimize_due(index: IndexDue, *, compaction_follows: bool) -> bool:
    """Whether an optimize is due on ``index``: it leaves live rows uncovered, or its segments are to be merged."""
    return index.unindexed_rows > 0 or segments_to_merge(index, compaction_follows=compaction_follows) is not None
