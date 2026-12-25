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

from catalog.core.query_bounds import refuse_rows_past_the_budget


CREATED: Final = "_row_created_at_version"
LAST_UPDATED: Final = "_row_last_updated_at_version"

#: Rows a scan of ids and versions reads at a time, 32 bytes each.
_ROWS_A_BATCH: Final = 8_192

#: What judging a commit holds for each row it moves: the row's id and the version it was created at, as read, in order and
#: as they grow (pylance 15.0.0, 2,319 MiB for 60M rows).
_BYTES_A_MOVED_ROW: Final = 40


class RowVersions(BaseModel):
    """The addresses and stable row ids of some rows, and the versions they were created and last updated at."""

    addresses: InstanceOf[np.ndarray]
    row_ids: InstanceOf[np.ndarray]
    created: InstanceOf[np.ndarray]
    last_updated: InstanceOf[np.ndarray]

    def where(self, chosen: npt.NDArray[np.bool_] | slice) -> Self:
        """The rows that a mask or a slice chooses."""
        return self.model_copy(update={name: getattr(self, name)[chosen] for name in type(self).model_fields})

    @property
    def fragment_ids(self) -> npt.NDArray[np.uint64]:
        """The fragment each row is in, the upper 32 bits of its address."""
        return self.addresses >> np.uint64(32)


class MovedRows(BaseModel):
    """The rows of a commit's new fragments that the table gave an id before, ordered by stable row id."""

    row_ids: InstanceOf[np.ndarray]
    created: InstanceOf[np.ndarray]
    #: Which of them the commit is known to have taken out of a fragment.
    found: InstanceOf[np.ndarray]

    def take(self, gone: RowVersions) -> None:
        """Mark off the rows that are among `gone`, rows the commit took out of a fragment.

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
    """The live rows of the fragments, a batch at a time, ordered by address."""
    fragments = sorted((fragment for fragment in dataset.get_fragments() if fragment.fragment_id in fragment_ids), key=lambda fragment: fragment.fragment_id)
    if not fragments:
        return
    names = ("_rowaddr", "_rowid", CREATED, LAST_UPDATED)
    # The scan answers the fragments in the order they are given (pylance 15.0.0).
    scanner = dataset.scanner(columns=[CREATED, LAST_UPDATED], with_row_id=True, with_row_address=True, fragments=fragments, batch_size=_ROWS_A_BATCH)
    for batch in scanner.to_batches():
        if batch.num_rows:
            addresses, row_ids, created, last_updated = (batch.column(name).to_numpy(zero_copy_only=False).astype(np.uint64) for name in names)
            yield RowVersions(addresses=addresses, row_ids=row_ids, created=created, last_updated=last_updated)


def side_by_side(before: Iterator[RowVersions], after: Iterator[RowVersions]) -> Iterator[tuple[RowVersions, RowVersions]]:
    """Each batch of `before`, with the rows of `after` up to its last address. Both are ordered by address.

    No more rows of `after` are held than one batch past those of `before`: a surplus is already rows that `before` lacks.
    """
    nothing = np.empty(0, np.uint64)
    none = RowVersions(addresses=nothing, row_ids=nothing, created=nothing, last_updated=nothing)
    held = next(after, None)
    for rows in before:
        parts, count, last = [none], 0, rows.addresses[-1]
        while held is not None and count <= len(rows.addresses) and held.addresses[0] <= last:
            until = int(np.searchsorted(held.addresses, last, "right"))
            parts.append(held.where(slice(until)))
            count += until
            held = held.where(slice(until, None)) if until < len(held.addresses) else next(after, None)
        yield rows, RowVersions(**{name: np.concatenate([getattr(part, name) for part in parts]) for name in RowVersions.model_fields})
    if held is not None:
        yield none, held


def came_from(moved: Iterator[RowVersions], sources: Iterator[RowVersions], *, ids: int) -> bool:
    """Whether every row of `moved` is in `sources` too, at one bit for each of the `ids` stable row ids given out."""
    present = np.zeros((ids + 63) // 64, np.uint64)
    count = 0
    for rows in moved:
        np.bitwise_or.at(present, rows.row_ids >> np.uint64(6), np.uint64(1) << (rows.row_ids & np.uint64(63)))
        count += len(rows.row_ids)
    # A version holds a stable row id once, so as many hits as rows is all of them.
    return count == sum(int((present[rows.row_ids >> np.uint64(6)] >> (rows.row_ids & np.uint64(63)) & np.uint64(1)).sum()) for rows in sources)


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

    Raises:
        TooManyRowsError: There are more of those than one request may hold.
        InvalidInputError: A row is false.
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
        count = len(row_ids) // rows.row_ids.itemsize
        refuse_rows_past_the_budget(count, _BYTES_A_MOVED_ROW, asked="commit refused: the commit writes rows that the table held before anew")
    ids = np.frombuffer(row_ids, np.uint64)
    order = np.argsort(ids, kind="stable")
    ids = ids[order]
    if int(np.bitwise_count(given).sum()) != new or (ids[1:] == ids[:-1]).any():
        raise InvalidInputError("commit refused: two new rows carry one stable row id")
    return MovedRows(row_ids=ids, created=np.frombuffer(created, np.uint64)[order], found=np.zeros(len(ids), np.bool_))


def refuse_restated(before: RowVersions, after: RowVersions, *, version: int) -> None:
    """Refuse a kept fragment that restates its rows' versions falsely. Both sides hold the same rows, in one order.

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
