"""The checks on the stable row ids and the row versions that a client's commit gives its rows.

The writer states them in its manifest. A reader of the change feed finds new and changed rows by them, so a false one hides
rows from it. A commit may touch any number of fragments, so what is held here grows with the rows it moves alone.
"""

from collections.abc import Iterator
from typing import Final, Self

import lance
import numpy as np
import numpy.typing as npt
from lance_namespace import InvalidInputError
from pydantic import BaseModel, InstanceOf


CREATED: Final = "_row_created_at_version"
LAST_UPDATED: Final = "_row_last_updated_at_version"

#: Rows a scan of ids and versions reads at a time, 24 bytes each.
_ROWS_A_BATCH: Final = 8_192

#: Rows of small fragments that are held and compared together, about what one ordinary fragment holds.
_ROWS_A_GROUP: Final = 100_000


class RowVersions(BaseModel):
    """The stable row ids of some rows and the versions they were created and last updated at."""

    row_ids: InstanceOf[np.ndarray]
    created: InstanceOf[np.ndarray]
    last_updated: InstanceOf[np.ndarray]

    def where(self, chosen: npt.NDArray[np.bool_] | npt.NDArray[np.intp] | slice) -> Self:
        """The rows that a mask, a list of positions or a slice chooses."""
        return self.model_copy(update={"row_ids": self.row_ids[chosen], "created": self.created[chosen], "last_updated": self.last_updated[chosen]})


class MovedRows(BaseModel):
    """The rows of a commit's new fragments that the table gave an id before, ordered by stable row id."""

    row_ids: InstanceOf[np.ndarray]
    created: InstanceOf[np.ndarray]
    #: Which of them the commit is known to have taken out of a fragment.
    found: InstanceOf[np.ndarray]

    def take(self, gone: RowVersions) -> None:
        """Mark off the rows that are among `gone`, the rows the commit took out of one fragment.

        Raises:
            InvalidInputError: One of them says it was created at another version.
        """
        moved = among(gone.row_ids, self.row_ids)
        at = np.searchsorted(self.row_ids, gone.row_ids[moved])
        _refuse_rows(self.row_ids[at], self.created[at] != gone.created[moved], "created at")
        self.found[at] = True

    def refuse_unfound(self, *, floor: int) -> None:
        """Refuse a row that the commit took out of no fragment."""
        if not self.found.all():
            raise InvalidInputError(f"commit refused: new rows reuse stable row ids below the table's next row id {floor} that this commit did not delete")

    def refuse_unfound_created_before(self, version: int) -> None:
        """Refuse a row that the commit took out of no fragment and that says it was created before `version`."""
        _refuse_rows(self.row_ids, ~self.found & (self.created != version), "created at")


def stated(fragment: lance.FragmentMetadata) -> tuple[object, object]:
    """All a fragment says of its rows' versions, to compare two versions of it."""
    created, last_updated = fragment.created_at_version_meta, fragment.last_updated_at_version_meta
    return created.json() if created else None, last_updated.json() if last_updated else None


def among(values: npt.NDArray[np.uint64], held: npt.NDArray[np.uint64]) -> npt.NDArray[np.bool_]:
    """For each of `values`, whether `held` contains it. `held` must be sorted."""
    at = np.searchsorted(held, values)
    found = at < len(held)
    found[found] = held[at[found]] == values[found]
    return found


def read(dataset: lance.LanceDataset, fragment_ids: set[int]) -> Iterator[RowVersions]:
    """The live rows of the fragments, a batch at a time."""
    for _, rows in _read(dataset, fragments_of(dataset, fragment_ids)):
        yield rows


def fragments_of(dataset: lance.LanceDataset, fragment_ids: set[int]) -> list[lance.LanceFragment]:
    """The fragments of `dataset` among `fragment_ids`."""
    return [fragment for fragment in dataset.get_fragments() if fragment.fragment_id in fragment_ids]


def _read(dataset: lance.LanceDataset, fragments: list[lance.LanceFragment]) -> Iterator[tuple[npt.NDArray[np.uint32], RowVersions]]:
    """The live rows of the fragments, a batch at a time, with the id of the fragment each row is in."""
    if not fragments:
        return
    names = ("_rowaddr", "_rowid", CREATED, LAST_UPDATED)
    scanner = dataset.scanner(columns=[CREATED, LAST_UPDATED], with_row_id=True, with_row_address=True, fragments=fragments, batch_size=_ROWS_A_BATCH)
    for batch in scanner.to_batches():
        addresses, row_ids, created, last_updated = (batch.column(name).to_numpy(zero_copy_only=False).astype(np.uint64) for name in names)
        yield (addresses >> np.uint64(32)).astype(np.uint32), RowVersions(row_ids=row_ids, created=created, last_updated=last_updated)


def grouped(fragments: list[lance.LanceFragment]) -> Iterator[list[lance.LanceFragment]]:
    """The fragments in groups to read together: a scan each costs more than reading a small fragment does."""
    group: list[lance.LanceFragment] = []
    rows = 0
    for fragment in fragments:
        held = fragment.metadata.physical_rows
        if group and rows + held > _ROWS_A_GROUP:
            yield group
            group, rows = [fragment], held
        else:
            group.append(fragment)
            rows += held
    if group:
        yield group


def by_fragment(dataset: lance.LanceDataset, fragments: list[lance.LanceFragment]) -> dict[int, RowVersions]:
    """The live rows of each of the fragments, ordered by stable row id."""
    none = np.empty(0, np.uint64)
    held, parts = [np.empty(0, np.uint32)], [RowVersions(row_ids=none, created=none, last_updated=none)]
    for fragment_ids, part in _read(dataset, fragments):
        held.append(fragment_ids)
        parts.append(part)
    of = np.concatenate(held)
    rows = RowVersions(
        row_ids=np.concatenate([part.row_ids for part in parts]),
        created=np.concatenate([part.created for part in parts]),
        last_updated=np.concatenate([part.last_updated for part in parts]),
    )
    order = np.lexsort((rows.row_ids, of))
    of, rows = of[order], rows.where(order)
    ids = [fragment.fragment_id for fragment in fragments]
    # An id of the array's own type, or numpy converts the whole array for the search.
    starts, ends = (np.searchsorted(of, np.array(ids, np.uint32), side).tolist() for side in ("left", "right"))
    return {fragment_id: rows.where(slice(start, end)) for fragment_id, start, end in zip(ids, starts, ends, strict=True)}


def live_row_ids(dataset: lance.LanceDataset, fragment_ids: set[int]) -> npt.NDArray[np.uint64]:
    """The stable row ids of the live rows of the fragments, sorted, at 8 bytes a row."""
    held = bytearray()
    for rows in read(dataset, fragment_ids):
        held += rows.row_ids.tobytes()
    row_ids = np.frombuffer(held, np.uint64)
    row_ids.sort()
    return row_ids


def refuse_false_new_rows(proposed: lance.LanceDataset, fragments: set[int], *, version: int, floor: int, ceiling: int) -> MovedRows:
    """Refuse new fragments in which two rows share an id, or a row says it was not written by this commit.

    Args:
        proposed: The version the commit proposes.
        fragments: Its new fragments.
        version: The number it takes.
        floor: The table's next stable row id before the commit.
        ceiling: The one after it, at most the commit's rows above `floor`.

    Returns:
        The rows whose ids are below `floor`, which the commit must have taken out of other fragments.
    """
    # One bit for each id the commit may give out.
    given = np.zeros((ceiling - floor + 63) // 64, np.uint64)
    new, row_ids, created = 0, bytearray(), bytearray()
    for rows in read(proposed, fragments):
        if (rows.row_ids >= ceiling).any():
            raise InvalidInputError(
                f"commit refused: new rows carry stable row ids at or past the version's next_row_id {ceiling}, which a later write would give out again"
            )
        moved = rows.row_ids < floor
        _refuse_rows(rows.row_ids, rows.last_updated != version, "last updated at")
        _refuse_rows(rows.row_ids, ~moved & (rows.created != version), "created at")
        at = rows.row_ids[~moved] - np.uint64(floor)
        np.bitwise_or.at(given, at >> np.uint64(6), np.uint64(1) << (at & np.uint64(63)))
        new += len(at)
        row_ids += rows.row_ids[moved].tobytes()
        created += rows.created[moved].tobytes()
    ids = np.frombuffer(row_ids, np.uint64)
    order = np.argsort(ids, kind="stable")
    ids = ids[order]
    if int(np.bitwise_count(given).sum()) != new or (ids[1:] == ids[:-1]).any():
        raise InvalidInputError("commit refused: two new rows carry one stable row id")
    return MovedRows(row_ids=ids, created=np.frombuffer(created, np.uint64)[order], found=np.zeros(len(ids), np.bool_))


def refuse_restated(before: RowVersions, after: RowVersions, *, version: int) -> None:
    """Refuse a kept fragment that restates its rows' versions falsely. Both sides hold the same rows, ordered by id.

    An operation that rewrites a column in place stamps the whole fragment as last updated by it (pylance 15.0.0).
    """
    _refuse_rows(after.row_ids, after.created != before.created, "created at")
    _refuse_rows(after.row_ids, (after.last_updated != version) & (after.last_updated != before.last_updated), "last updated at")


def _refuse_rows(row_ids: npt.NDArray[np.uint64], wrong: npt.NDArray[np.bool_], said: str) -> None:
    if wrong.any():
        raise InvalidInputError(
            f"commit refused: the commit says rows were {said} another version than they were (stable row ids {row_ids[wrong][:5].tolist()}); leave "
            "the row version metadata out of a fragment you describe yourself, and Lance fills it in"
        )
