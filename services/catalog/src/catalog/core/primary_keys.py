"""Refuses a write that would repeat a value of a table's declared primary key.

Lance records the key and checks it on no write, and once two rows hold one key value, every later merge that matches it
is refused as ambiguous. So a write is judged within its own rows and against the rows the table holds. A table that
declares no key is not judged.

An insert is judged by Lance itself, in the merge that appends the rows (`plan_new_keys`), so two inserts racing one key
land it once. Every commit is judged again before it is finalized (`refuse_repeats_in_version`), because a merge on other
columns or an update can repeat a key too.
"""

import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, cast

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
from lance.schema import LanceSchema
from lance_namespace import InvalidInputError

from catalog.core.lance_refusals import shortened
from catalog.core.query_bounds import refuse_rows_past_the_budget
from catalog.core.scan_bounds import row_width, rows_a_batch
from catalog.core.value_bytes import encoded_rows, kernel


if TYPE_CHECKING:
    import lance
    from lance import Transaction
    from lance.fragment import LanceFragment


#: How many key values a refusal names at most.
_SAMPLE: Final = 5

#: The most written keys the scan of the carried rows is narrowed by, which a scalar index on the key can answer. Above
#: it the scan reads every carried key: the filter costs 1.5 KB a key as Lance plans it (measured on pylance 15.0.0, 1.5 GB
#: for a million).
_MOST_KEYS_IN_A_FILTER: Final = 10_000

#: The most rows a table may hold when a key is named over them. Comparing 8M keys takes 105 MiB for integers and 155 MiB for
#: strings of 36 characters, in about a second, and 20M take 210 and 270 MiB (pylance 15.0.0, a local disk).
MOST_ROWS_A_KEY_IS_NAMED_OVER: Final = 8_000_000

#: The most rows a batch of that comparison holds, and the scan's read-ahead, which Lance otherwise sets by the host's cores.
_MOST_ROWS_A_BATCH: Final = 4_096
_IO_BUFFER_BYTES: Final = 16 * 1024 * 1024

#: What judging a commit holds for each key it writes: the key's hash, sorted in place. The batches come on top of it.
_BYTES_A_NEW_KEY: Final = 8

#: How many sorted hashes are searched at a time for two that meet, since every one of them may.
_HASHES_A_LOOK: Final = 1_000_000

#: How many hashes that meet are compared by value in one pass over the rows. Rows with a repeat are refused in the first.
_HASHES_A_PASS: Final = 1_000

#: Lance's refusal of a matched row under `when_matched_fail` (pylance 12), ending in a Rust source location:
#: `Merge insert failed: found matching row with key values: id = 3, /...rs:1:2`.
_HELD_KEY = re.compile(r"found matching row with key values: (?P<keys>.*?)(?:, /\S+:\d+:\d+)?$", re.DOTALL)


def key_columns(schema: LanceSchema) -> list[str]:
    """The primary key's column paths in key order, dotted for a field in a struct; empty when no key is declared."""
    paths: dict[int, str] = {}
    pending = [(field, "") for field in schema.fields()]
    while pending:
        field, prefix = pending.pop()
        path = f"{prefix}{field.name()}"
        paths[field.id()] = path
        pending.extend((child, f"{path}.") for child in field.children())
    return [paths[field.id()] for field in schema.unenforced_primary_key()]


def declared_key(schema: pa.Schema) -> list[str]:
    """The primary key an Arrow schema declares, as `key_columns` names it.

    A schema Lance cannot convert, such as one with a nullable key, answers no key: the write that follows is refused with
    Lance's own message.
    """
    try:
        return key_columns(LanceSchema.from_pyarrow(schema))
    except ValueError:
        return []


def _column(rows: pa.Table, path: str) -> pa.Array | pa.ChunkedArray:
    head, *rest = path.split(".")
    column: pa.Array | pa.ChunkedArray = rows.column(head)
    for name in rest:
        # Only a struct has a field beneath it, and pyarrow ships no types.
        column = cast(pa.StructArray, column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column).field(name)
    return column


def _key_rows(rows: pa.Table, keys: Sequence[str]) -> pa.Table:
    return pa.table({key: _column(rows, key) for key in keys})


def _top_columns(keys: Sequence[str]) -> list[str]:
    """The top-level columns holding the key paths, each once, in key order."""
    return list(dict.fromkeys(key.split(".", 1)[0] for key in keys))


def _carries(rows: pa.Table, keys: Sequence[str]) -> bool:
    """Whether `rows` carry every key column. When they do not, the write itself refuses the schema."""
    return bool(keys) and all(column in rows.column_names for column in _top_columns(keys))


def refuse_repeats_within(rows: pa.Table, keys: Sequence[str], *, door: str) -> None:
    """Refuse `rows` when two of them carry one value of the key.

    Raises:
        InvalidInputError: A key value repeats within `rows`.
    """
    if rows.num_rows < 2 or not _carries(rows, keys):
        return
    held = _key_rows(rows, keys)
    order, ordered = _ordered(held)
    again = kernel("equal", ordered.slice(1), ordered.slice(0, len(ordered) - 1)).to_numpy(zero_copy_only=False)
    # The first of each run of equal keys: one the next row repeats and the one before does not hold.
    runs = np.flatnonzero(again & ~np.concatenate([[False], again[:-1]]))
    if len(runs):
        # The sort is stable, so a run's first row is the earliest that holds its key.
        sample = held.take(pa.array(np.sort(order.to_numpy()[runs])[:_SAMPLE])).to_pylist()
        raise InvalidInputError(
            f"{door} refused: {len(runs)} value(s) of the table's primary key ({', '.join(keys)}) repeat within the rows written, e.g. {sample}. "
            "A repeated key makes every later merge on it ambiguous; send each key once"
        )


def _ordered(held: pa.Table) -> tuple[pa.Array, pa.Array]:
    """The order that sorts the key rows ``held``, and their keys in it as bytes (:mod:`catalog.core.value_bytes`).

    Sorted rather than hashed: measured on pyarrow 25.0.0 over 5M int64 keys, 220 MB at the peak against 400 for a
    ``group_by`` and 1,000 for ``unique``.
    """
    keyed = encoded_rows(held.columns, held.num_rows)
    order = kernel("array_sort_indices", keyed)
    return order, keyed.take(order)


def joinable(rows: pa.Table, keys: Sequence[str]) -> bool:
    """Whether Lance can merge `rows` on `keys`: the rows carry the key, and none of it lies in a struct."""
    return _carries(rows, keys) and not any("." in key for key in keys)


@contextmanager
def _refusing_held_keys(door: str) -> Generator[None]:
    """Turn Lance's refusal of a held key into a 400 that names the key."""
    try:
        yield
    except OSError as exc:
        held = _HELD_KEY.search(shortened(str(exc)))
        if held is None:
            raise
        raise InvalidInputError(
            f"{door} refused: the table already holds a row with primary key {held.group('keys')}. "
            "An append may only add new keys; change an existing row with merge_insert or update"
        ) from exc


def plan_new_keys(dataset: lance.LanceDataset, rows: pa.Table, keys: Sequence[str], *, door: str) -> tuple[Transaction, dict[str, Any]]:
    """Plan the append of `rows` without committing it, and return the transaction with Lance's row counts.

    Raises:
        InvalidInputError: `dataset` holds a row with one of the key values.
    """
    with _refusing_held_keys(door):
        return dataset.merge_insert(list(keys)).when_matched_fail().when_not_matched_insert_all().execute_uncommitted(rows)


def _key_ids(dataset: lance.LanceDataset) -> set[int]:
    return {field.id() for field in dataset.lance_schema.unenforced_primary_key()}


def _keys_written_since(proposed: lance.LanceDataset, followed: lance.LanceDataset | None) -> tuple[list[LanceFragment], list[LanceFragment]]:
    """`proposed`'s fragments whose key values were written since `followed`, and the ones whose keys are as they were.

    A fragment that is not new still counts as written when it has a new data file holding a key field: Lance's
    `DataReplacement` swaps a fragment's file and adds no fragment.
    """
    key_ids = _key_ids(proposed)
    held = {fragment.fragment_id: {data_file.path for data_file in fragment.metadata.files} for fragment in followed.get_fragments()} if followed else {}
    written: list[LanceFragment] = []
    carried: list[LanceFragment] = []
    for fragment in proposed.get_fragments():
        files = held.get(fragment.fragment_id)
        keyed = files is None or any(data_file.path not in files and key_ids.intersection(data_file.fields) for data_file in fragment.metadata.files)
        (written if keyed else carried).append(fragment)
    return written, carried


def _names_another_key(proposed: lance.LanceDataset, followed: lance.LanceDataset) -> bool:
    """Whether `proposed` declares another key than `followed` over rows that `followed` holds. A new table's own files are not."""
    if _key_ids(proposed) == _key_ids(followed):
        return False
    held = {data_file.path for fragment in followed.get_fragments() for data_file in fragment.metadata.files}
    return any(data_file.path in held for fragment in proposed.get_fragments() for data_file in fragment.metadata.files)


def _held_keys(
    dataset: lance.LanceDataset, keys: Sequence[str], fragments: list[LanceFragment], *, narrowed: pc.Expression | None = None
) -> Generator[tuple[pa.Table, pa.Array]]:
    """The key of every row of `fragments` that `narrowed` leaves, a small batch at a time, and the same as bytes."""
    columns = _top_columns(keys)
    batch_rows = rows_a_batch(row_width(dataset, columns).plain, most=_MOST_ROWS_A_BATCH)
    scanner = dataset.scanner(
        columns=columns,
        fragments=fragments,
        filter=narrowed,
        batch_size=batch_rows,
        batch_readahead=2,
        fragment_readahead=1,
        io_buffer_size=_IO_BUFFER_BYTES,
    )
    for batch in scanner.to_batches():
        held = _key_rows(pa.Table.from_batches([batch]), keys)
        yield held, encoded_rows(held.columns, held.num_rows)


def _hashes(keyed: pa.Array) -> npt.NDArray[np.int64]:
    return np.fromiter(map(hash, keyed.to_pylist()), np.int64, len(keyed))


def _sorted_hashes(dataset: lance.LanceDataset, keys: Sequence[str], fragments: list[LanceFragment], *, rows: int) -> npt.NDArray[np.int64]:
    """A hash of the key of each of the `rows` rows of `fragments`, sorted, at 8 bytes a row."""
    hashes, at = np.empty(rows, np.int64), 0
    for _, keyed in _held_keys(dataset, keys, fragments):
        hashes[at : at + len(keyed)] = _hashes(keyed)
        at += len(keyed)
    hashes.sort()
    return hashes


def _that_meet(hashes: npt.NDArray[np.int64]) -> Generator[npt.NDArray[np.int64]]:
    """The hashes that occur more than once among the sorted `hashes`, `_HASHES_A_PASS` at a time."""
    for start in range(0, len(hashes), _HASHES_A_LOOK):
        part = hashes[start : start + _HASHES_A_LOOK + 1]
        met = np.unique(part[1:][part[1:] == part[:-1]])
        yield from (met[first : first + _HASHES_A_PASS] for first in range(0, len(met), _HASHES_A_PASS))


def _keys_hashed_to(
    dataset: lance.LanceDataset, keys: Sequence[str], fragments: list[LanceFragment], *, among: npt.NDArray[np.int64]
) -> Generator[tuple[bytes, pa.Table]]:
    """Each key of `fragments` whose hash is in `among`, as bytes, with its row."""
    for held, keyed in _held_keys(dataset, keys, fragments):
        for row in np.flatnonzero(np.isin(_hashes(keyed), among)).tolist():
            yield keyed[row].as_py(), held.slice(row, 1)


def _first_repeat(dataset: lance.LanceDataset, keys: Sequence[str], fragments: list[LanceFragment], *, hashes: npt.NDArray[np.int64]) -> str | None:
    """The first key found that two rows of `fragments` hold, as text. `hashes` are the sorted hashes of all their keys.

    Only the keys whose hashes meet are read again, by value, so two keys that share a hash are never taken for a repeat.
    """
    for met in _that_meet(hashes):
        seen: set[bytes] = set()
        for key, row in _keys_hashed_to(dataset, keys, fragments, among=met):
            if key in seen:
                return str(row.to_pylist()[0])
            seen.add(key)
    return None


def _refuse_a_key_the_rows_repeat(dataset: lance.LanceDataset, keys: Sequence[str], *, door: str) -> None:
    """Refuse to name the key when two rows of `dataset` carry one value of it, or when it has too many rows to compare."""
    rows = dataset.count_rows()
    if rows > MOST_ROWS_A_KEY_IS_NAMED_OVER:
        raise InvalidInputError(
            f"{door} refused: the table holds {rows:,} rows, and a primary key is named over at most {MOST_ROWS_A_KEY_IS_NAMED_OVER:,}, since each "
            "row's key is compared with every other's. Create a new table with its key and write the rows to it"
        )
    fragments = dataset.get_fragments()
    if (repeated := _first_repeat(dataset, keys, fragments, hashes=_sorted_hashes(dataset, keys, fragments, rows=rows))) is not None:
        raise InvalidInputError(
            f"{door} refused: the table holds more than one row with primary key {repeated}, and a key names one row. "
            "Delete the repeated rows first, or name another key"
        )


def _first_held_key(
    dataset: lance.LanceDataset, keys: Sequence[str], hashes: npt.NDArray[np.int64], *, new: list[LanceFragment], carried: list[LanceFragment]
) -> str | None:
    """The first key found that a row of `carried` and one of `new` both hold, as text. `hashes` are the sorted hashes of the new keys."""
    first, narrowed = keys[0], None
    if "." not in first and len(hashes) <= _MOST_KEYS_IN_A_FILTER:
        # The filter only narrows the scan, and is left out for a field inside a struct; the comparison below decides.
        narrowed = pc.field(first).isin(pa.concat_tables(held.select([first]) for held, _ in _held_keys(dataset, keys, new)).column(first).unique())
    for _, keyed in _held_keys(dataset, keys, carried, narrowed=narrowed):
        hashed = _hashes(keyed)
        nearest = hashes[np.minimum(np.searchsorted(hashes, hashed), len(hashes) - 1)]
        if not (met := hashed == nearest).any():
            continue
        shared = {keyed[row].as_py() for row in np.flatnonzero(met).tolist()}
        if repeated := next((row for key, row in _keys_hashed_to(dataset, keys, new, among=hashed[met]) if key in shared), None):
            return str(repeated.to_pylist()[0])
    return None


def refuse_repeats_in_version(proposed: lance.LanceDataset, followed: lance.LanceDataset | None, *, door: str) -> None:
    """Refuse the uncommitted version `proposed` when a row whose key it wrote shares that key with any other row.

    `followed` is the version it was built on, `None` for a table's first. An update or merge writes a changed row to a new
    fragment and deletes it from the old one, so a row is never compared with itself.

    Raises:
        TooManyRowsError: The version writes more keys than one request may hold a hash of.
        InvalidInputError: A key value repeats, or the version names a key over more than `MOST_ROWS_A_KEY_IS_NAMED_OVER` rows.
    """
    keys = key_columns(proposed.lance_schema)
    if not keys:
        return
    if followed is not None and _names_another_key(proposed, followed):
        _refuse_a_key_the_rows_repeat(proposed, keys, door=door)
        return
    new, carried = _keys_written_since(proposed, followed)
    rows = sum(fragment.count_rows() for fragment in new)
    if rows == 0:
        return
    refuse_rows_past_the_budget(rows, _BYTES_A_NEW_KEY, asked=f"{door} refused: the commit writes the primary key of {rows:,} rows")
    hashes = _sorted_hashes(proposed, keys, new, rows=rows)
    if (repeated := _first_repeat(proposed, keys, new, hashes=hashes)) is not None:
        raise InvalidInputError(
            f"{door} refused: the rows written hold more than one row with primary key {repeated}. "
            "A repeated key makes every later merge on it ambiguous; send each key once"
        )
    if carried and (held := _first_held_key(proposed, keys, hashes, new=new, carried=carried)) is not None:
        raise InvalidInputError(
            f"{door} refused: the table already holds a row with primary key {held}, which this write would repeat. "
            "A repeated key makes every later merge on it ambiguous; change the existing row with merge_insert on the key, or update"
        )
