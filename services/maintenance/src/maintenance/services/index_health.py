"""Reads what a dataset's indices cover off its manifest, to tell which ones an optimize is due on.

Never call `stats.index_stats` here. It reads files under `_indices/`, which maintenance's store session may not read. With
two segments covering one fragment it also commits index changes and then crashes the process (pylance 13.0.0).
"""

from typing import Final

import lance

from lakehouse.records.maintenance_due import IndexDue


#: An index with more segments than this is due a merge even when no compaction follows.
MAX_SEGMENTS: Final = 4

#: The rows a PQ index needs before it can be trained: one for each of the 256 entries of an 8-bit codebook. With fewer, an
#: optimize commits a version whose index still covers nothing (pylance 15.0.0). The other vector indices need no minimum.
ROWS_TO_TRAIN_PQ: Final = 256


def _live_rows(fragment: lance.LanceFragment) -> int:
    deleted = fragment.metadata.deletion_file.num_deleted_rows if fragment.metadata.deletion_file is not None else 0
    return fragment.metadata.physical_rows - (deleted or 0)


def user_indices(ds: lance.LanceDataset) -> list[IndexDue]:
    """Every index of `ds` with the live rows it leaves uncovered and its segment count, by name.

    System indices (`__` names) are left out, and so is a PQ index that the table holds too few rows to train. A describe
    that fails raises: read as "no indices", it would delete the table's due record.
    """
    described = list(ds.describe_indices())
    live = {fragment.fragment_id: _live_rows(fragment) for fragment in ds.get_fragments()}
    read: list[IndexDue] = []
    for index in described:
        if not index.name or index.name.startswith("__"):
            continue
        covered = {fragment_id for segment in index.segments for fragment_id in segment.fragment_ids}
        if not covered and index.index_type.endswith("PQ") and sum(live.values()) < ROWS_TO_TRAIN_PQ:
            continue
        unindexed_rows = sum(rows for fragment_id, rows in live.items() if fragment_id not in covered)
        read.append(IndexDue(name=index.name, index_type=index.index_type, unindexed_rows=unindexed_rows, segments=len(index.segments)))
    return sorted(read, key=lambda index: index.name)


def segments_to_merge(index: IndexDue, *, compaction_follows: bool) -> int | None:
    """The `num_indices_to_merge` an optimize of `index` passes, or `None` when it needs no merge.

    A plain `optimize_indices()` appends one more segment to a vector index each time (pylance 13.0.0), so segments are
    merged past `MAX_SEGMENTS`. Before a compaction any second segment is merged, because compaction only joins fragments
    that the same segments cover (pylance 15.0.0).
    """
    if index.segments > MAX_SEGMENTS or (compaction_follows and index.segments > 1):
        return index.segments
    return None


def optimize_due(index: IndexDue, *, compaction_follows: bool) -> bool:
    """Whether `index` leaves live rows uncovered or has segments to merge."""
    return index.unindexed_rows > 0 or segments_to_merge(index, compaction_follows=compaction_follows) is not None
