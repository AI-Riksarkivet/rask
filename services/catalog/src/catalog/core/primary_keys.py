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
import pyarrow as pa
import pyarrow.compute as pc
from lance.schema import LanceSchema
from lance_namespace import InvalidInputError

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
        held = _HELD_KEY.search(str(exc))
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


def fragments_since(proposed: lance.LanceDataset, followed: lance.LanceDataset | None) -> tuple[list[LanceFragment], list[LanceFragment]]:
    """The fragments `proposed` adds to `followed`, the version before it, and the ones it carries over.

    `followed` is `None` for a table's first version.
    """
    held = {fragment.fragment_id for fragment in followed.get_fragments()} if followed is not None else set()
    fragments = proposed.get_fragments()
    return [fragment for fragment in fragments if fragment.fragment_id not in held], [fragment for fragment in fragments if fragment.fragment_id in held]


def _keys_written_since(
    proposed: lance.LanceDataset, followed: lance.LanceDataset | None, key_ids: set[int]
) -> tuple[list[LanceFragment], list[LanceFragment]]:
    """`proposed`'s fragments whose key values were written since `followed`, and the ones whose keys are as they were.

    A fragment that is not new still counts as written when it has a new data file holding a key field: Lance's
    `DataReplacement` swaps a fragment's file and adds no fragment.
    """
    held = {fragment.fragment_id: {data_file.path for data_file in fragment.metadata.files} for fragment in followed.get_fragments()} if followed else {}
    written: list[LanceFragment] = []
    carried: list[LanceFragment] = []
    for fragment in proposed.get_fragments():
        files = held.get(fragment.fragment_id)
        keyed = files is None or any(data_file.path not in files and key_ids.intersection(data_file.fields) for data_file in fragment.metadata.files)
        (written if keyed else carried).append(fragment)
    return written, carried


def refuse_repeats_in_version(proposed: lance.LanceDataset, followed: lance.LanceDataset | None, *, door: str) -> None:
    """Refuse the uncommitted version `proposed` when a row whose key it wrote shares that key with any other row.

    `followed` is the version it was built on, `None` for a table's first. An update or merge writes a changed row to a new
    fragment and deletes it from the old one, so a row is never compared with itself.

    Raises:
        InvalidInputError: A key value repeats.
    """
    keys = key_columns(proposed.lance_schema)
    if not keys:
        return
    new, carried = _keys_written_since(proposed, followed, {field.id() for field in proposed.lance_schema.unenforced_primary_key()})
    if not new:
        return
    rows = proposed.scanner(columns=_top_columns(keys), fragments=new).to_table()
    refuse_repeats_within(rows, keys, door=door)
    if not carried or rows.num_rows == 0 or not _carries(rows, keys):
        return
    written, first = _key_rows(rows, keys), keys[0]
    # The filter only narrows the scan, and is left out for a field inside a struct; the search below decides.
    narrowed = pc.field(first).isin(written.column(first).unique()) if "." not in first and rows.num_rows <= _MOST_KEYS_IN_A_FILTER else None
    _, ordered = _ordered(written)
    for batch in proposed.scanner(columns=_top_columns(keys), fragments=carried, filter=narrowed).to_batches():
        kept = _key_rows(pa.Table.from_batches([batch]), keys)
        keyed = encoded_rows(kept.columns, kept.num_rows)
        nearest = kernel("min_element_wise", kernel("search_sorted", ordered, keyed), pa.scalar(len(ordered) - 1, pa.uint64()))
        shared = kept.filter(kernel("equal", ordered.take(nearest), keyed))
        if shared.num_rows:
            raise InvalidInputError(
                f"{door} refused: the table already holds a row with primary key {shared.slice(0, 1).to_pylist()[0]}, which this write would repeat. "
                "A repeated key makes every later merge on it ambiguous; change the existing row with merge_insert on the key, or update"
            )
