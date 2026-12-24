"""The check that a client's commit describes the index segments the table holds as they were.

A query trusts a segment for every fragment its bitmap names, so one that claims rows it was not built over hides them. The
fields and lengths below are those of `lance_docs/lance/format/index/index.md` § Index Metadata.
"""

from collections import Counter
from collections.abc import Callable, Mapping
from typing import Final

import lance
from lance_namespace import InvalidInputError
from pydantic import BaseModel, InstanceOf

from catalog.core.manifest_bytes import IndexEntry
from catalog.services import client_fragments, row_digests, row_versions


#: From which `index_version` on a segment finds its rows by address, where an older one stores their stable row ids
#: (`lance_docs/lance/format/index/scalar/`, and measured for a vector index on pylance 15.0.0). Only a segment that stores
#: ids still finds a row that moved to another fragment. The types left out never store them.
_ADDRESSES_FROM: Final = frozendict(
    {
        "BTreeIndexDetails": 1,
        "BitmapIndexDetails": 1,
        "NGramIndexDetails": 1,
        "RTreeIndexDetails": 1,
        "MinHashLshIndexDetails": 1,
        "LabelListIndexDetails": 2,
        "InvertedIndexDetails": 4,
        "VectorIndexDetails": 4,
        # An older Lance wrote no details.
        "": 4,
    }
)


class HeldIndices(BaseModel):
    """What the rule reads: the index entries of two versions, and the rows that move between them."""

    before: list[IndexEntry]
    after: list[IndexEntry]
    followed: InstanceOf[lance.LanceDataset]
    proposed: InstanceOf[lance.LanceDataset]
    #: The fragments the commit adds.
    new: set[int]
    #: The fragments it takes rows out of, whole or by a deletion file.
    taken_from: set[int]
    #: Whether another rule compares every value of the rows it moves.
    values_compared: bool


def refuse_changed(indices: HeldIndices, *, files_of: Callable[[IndexEntry], Mapping[str, int]]) -> None:
    """Refuse a held segment that the commit lists twice, describes anew, or extends over rows it does not cover.

    Lance writes an untouched entry back byte for byte. It takes a fragment out of the bitmap when the indexed column is
    rewritten there. It adds a new fragment, in a compaction or an update of other columns, where every row of it comes from
    fragments the segment covered (pylance 15.0.0).

    Args:
        indices: The two versions.
        files_of: The files a segment has in the store, by name, with their sizes.
    """
    held = {entry.uuid: entry for entry in indices.before}
    listed = Counter(entry.uuid for entry in indices.after)
    widened: list[tuple[IndexEntry, IndexEntry]] = []
    for entry in indices.after:
        if (was := held.get(entry.uuid)) is None or was == entry:
            continue
        if listed[entry.uuid] > 1 or (entry.rest, entry.index_version) != (was.rest, was.index_version):
            raise InvalidInputError(
                f"commit refused: the commit describes index {was.name!r}, segment {was.uuid}, in other words than the table does; a segment keeps its "
                "name, fields, type and base, so build the index again under a new one"
            )
        if entry.files != was.files:
            _refuse_false_files(was, entry, files_of)
        if entry.fragment_bitmap != was.fragment_bitmap:
            widened.append((was, entry))
    if widened:
        _refuse_claimed_rows(indices, widened)


def refuse_stale(proposed: lance.LanceDataset, rewritten: Mapping[int, set[int]]) -> None:
    """Refuse a segment that covers a fragment whose values of an indexed field the commit writes anew.

    Args:
        proposed: The version to judge.
        rewritten: The ids of the fields that are in another data file than before, by the fragment that keeps its rows.
    """
    shapes = client_fragments.field_shapes(proposed)
    written: dict[int, set[int]] = {}
    for fragment_id, field_ids in rewritten.items():
        # A data file names the leaves alone, and an index over a list names the list.
        for leaf in field_ids:
            at: int | None = leaf
            while at is not None and at in shapes:
                written.setdefault(at, set()).add(fragment_id)
                at = shapes[at].parent
    for index in proposed.describe_indices():
        for segment in index.segments:
            anew = {fragment_id for field_id in [*index.fields, *(segment.covering_fields or [])] for fragment_id in written.get(field_id, ())}
            if stale := anew & set(segment.fragment_ids):
                raise InvalidInputError(
                    f"commit refused: the commit writes a column of index {index.name!r} anew in fragment(s) {sorted(stale)[:5]}, which the index still "
                    "covers, so queries would answer with the old values; name the column in fields_modified, and Lance takes the fragments out of the index"
                )


def _refuse_false_files(was: IndexEntry, entry: IndexEntry, files_of: Callable[[IndexEntry], Mapping[str, int]]) -> None:
    """Lance lists the files of a segment that an older version wrote without them, with any commit (pylance 15.0.0)."""
    present = {} if was.files else files_of(was)
    if any(present.get(name) != size for name, size in entry.files.items()) or not entry.files:
        raise InvalidInputError(f"commit refused: the commit lists other files or sizes for index {was.name!r}, segment {was.uuid}, than it has")


def _refuse_claimed_rows(indices: HeldIndices, changed: list[tuple[IndexEntry, IndexEntry]]) -> None:
    """Each fragment a segment gains is new and holds only live rows it covered, with the values it was built over."""
    covered_before, covered_after = _segments(indices.followed), _segments(indices.proposed)
    for was, entry in changed:
        before, after = covered_before.get(was.uuid), covered_after.get(was.uuid)
        gained = (after.fragment_ids if after else set()) - (before.fragment_ids if before else set())
        if not gained:
            continue
        refusal = InvalidInputError(
            f"commit refused: index {was.name!r} covers fragment(s) {sorted(gained)[:5]} that segment {was.uuid} was not built over, and queries would miss "
            "their rows; leave them out, and add them with optimize_indices"
        )
        kind = entry.type_url.rpartition(".")[2]
        follows_rows = indices.followed.has_stable_row_ids and entry.index_version < _ADDRESSES_FROM.get(kind, 0)
        if before is None or not follows_rows or not gained <= indices.new:
            raise refusal
        sources = before.fragment_ids & indices.taken_from
        carried = _come_from(indices, gained, sources) if indices.values_compared else _keep_their_values(indices, gained, sources, field_ids=before.field_ids)
        if not carried:
            raise refusal


def _come_from(indices: HeldIndices, gained: set[int], sources: set[int]) -> bool:
    """Whether every row of the new fragments `gained` was in one of `sources`, when the commit's new rows are those it took out."""
    if sources == indices.taken_from:
        return True
    moved = row_versions.live_row_ids(indices.proposed, gained)
    # A version holds a stable row id once, so as many hits as rows is all of them.
    return sum(int(row_versions.among(rows.row_ids, moved).sum()) for rows in row_versions.read(indices.followed, sources)) == len(moved)


def _keep_their_values(indices: HeldIndices, gained: set[int], sources: set[int], *, field_ids: list[int]) -> bool:
    """Whether every row of the new fragments `gained` was in one of `sources`, with the same values in the fields."""
    moved = row_versions.live_row_ids(indices.proposed, gained)
    return row_digests.compared(
        row_digests.Rows(dataset=indices.followed, fragment_ids=sources, columns=_columns(indices.followed, field_ids), only=moved),
        row_digests.Rows(dataset=indices.proposed, fragment_ids=gained, columns=_columns(indices.proposed, field_ids)),
    ).same


class _Segment(BaseModel):
    fragment_ids: set[int]
    #: The indexed fields and those whose values the index holds beside them.
    field_ids: list[int]


def _segments(dataset: lance.LanceDataset) -> dict[str, _Segment]:
    return {
        str(segment.uuid): _Segment(fragment_ids=set(segment.fragment_ids), field_ids=[*index.fields, *(segment.covering_fields or [])])
        for index in dataset.describe_indices()
        for segment in index.segments
    }


def _columns(dataset: lance.LanceDataset, field_ids: list[int]) -> dict[str, str]:
    """What to read for the values of the fields `field_ids`: of one inside a list, the whole list."""
    shapes = client_fragments.field_shapes(dataset)
    columns: dict[str, str] = {}
    for field_id in field_ids:
        shape = shapes.get(field_id)
        while shape is not None and shape.sql is None and shape.parent is not None:
            shape = shapes[shape.parent]
        if shape is not None and shape.sql is not None:
            columns[str(field_id)] = shape.sql
    return columns
