"""How wide a table's rows are, how many of them a scan reads at a time, and how much memory one request may take.

Lance reads in batches of rows, whatever their size, so a batch of a table of large values can exceed the pod's memory.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Final, cast

import lance
import pyarrow as pa
from pydantic import BaseModel, ConfigDict

from catalog.core.blobs import blob_descriptors, holds_blob
from lakehouse.lancekit.lance_session import cache_budget_bytes


__all__ = [
    "PROCESS_BATCH_ROWS",
    "ROWS_READ_AHEAD",
    "RowWidth",
    "columns_named_in",
    "holds_a_text",
    "path_widths",
    "request_budget_bytes",
    "row_width",
    "rows_a_batch",
    "rows_a_batch_reading",
]


#: Rows a batch where no caller can pass a batch size: `update`, `delete`, `merge_insert` and the namespace's own query,
#: explain and analyze. On pylance 15.0.0 an update of rows of 1 MB holds six batches at once, which is 6 GB at 1,024 rows.
#: A small batch costs a narrow table time. Over 2,000,000 rows at 1,024, 128 and 64 rows, a count by a number takes 0.05,
#: 0.27 and 0.48 s, a filter that finds ten rows 0.04, 0.16 and 0.29 s, an update of 500,000 rows 0.40, 0.84 and 1.37 s, and
#: a flat vector search over 400,000 vectors of 128 numbers 0.14, 0.24 and 0.37 s.
PROCESS_BATCH_ROWS: Final = 128

#: The rows such an operation reads ahead.
ROWS_READ_AHEAD: Final = 6 * PROCESS_BATCH_ROWS

#: The most rows a batch of a scan that is given its batch size holds, and the bytes it aims at.
_MOST_ROWS_A_BATCH: Final = 1024
_BATCH_BYTES: Final = 8 << 20

#: The rows read to estimate the width of variable-width columns.
_SAMPLE_ROWS: Final = 16

_TEXT_TYPES: Final = (pa.string(), pa.large_string(), pa.string_view(), pa.binary(), pa.large_binary(), pa.binary_view())

#: The share of the pod's memory one request may take. The caches and the process itself hold most of the rest.
_REQUEST_SHARE: Final = 1 / 3
_LIMIT_WHERE_THERE_IS_NONE: Final = 1 << 30


class RowWidth(BaseModel):
    """The bytes one row takes in memory, an estimate where a column has a variable width."""

    model_config = ConfigDict(frozen=True)

    #: By column, a nested one by the column it is in. A blob column counts with its descriptor alone.
    columns: dict[str, int]
    #: The bytes of the row's blobs, which only a scan that asks for them reads.
    blobs: int

    @property
    def plain(self) -> int:
        return sum(self.columns.values())


def request_budget_bytes() -> int:
    """The bytes one request may hold: a third of the pod's memory limit, and of 1 GiB where there is none."""
    budget = cache_budget_bytes(fraction=_REQUEST_SHARE)
    return int(_LIMIT_WHERE_THERE_IS_NONE * _REQUEST_SHARE) if budget is None else budget


def rows_a_batch(row_bytes: int, *, most: int = _MOST_ROWS_A_BATCH) -> int:
    """How many rows of `row_bytes` a scan reads at a time, from 1 to `most`."""
    return min(most, max(1, _BATCH_BYTES // max(1, row_bytes)))


def rows_a_batch_reading(source: lance.LanceDataset | lance.LanceFragment, *expressions: str) -> int:
    """How many rows a scan of `source` reads at a time, when it reads only what the SQL `expressions` name."""
    return rows_a_batch(row_width(source, columns_named_in(source.schema, *expressions)).plain)


def row_width(source: lance.LanceDataset | lance.LanceFragment, columns: Sequence[str] | Mapping[str, str] | None = None) -> RowWidth:
    """The width of a row of `columns`, by name or an expression for each name; `None` is every column.

    Variable-width columns are sampled from rows spread over the table, since a table often begins with nulls or small
    values. The sizes in the manifest cannot serve, since they are compressed.
    """
    projection = dict(columns) if isinstance(columns, Mapping) else list(source.schema.names if columns is None else columns)
    if not projection:
        return RowWidth(columns={}, blobs=0)
    schema = source.scanner(columns=projection, limit=1).projected_schema
    widths = {field.name: _fixed_width(field.type) for field in schema}
    fixed = {name: width for name, width in widths.items() if width is not None}
    variable = [position for position, width in enumerate(widths.values()) if width is None]
    if not variable:
        return RowWidth(columns=fixed, blobs=0)
    # The sample names its own columns: `take` answers a path such as `s.a` as the column `s` (pylance 15.0.0).
    sample = _sample(source, _narrowed(projection, variable))
    taken = {name: _each(_bytes_of(sample.column(name)), sample.num_rows) for name in sample.column_names}
    # An alias may have the name of a blob column that it does not read.
    return RowWidth(columns=fixed | taken, blobs=0 if isinstance(columns, Mapping) else _blob_bytes(source.schema, sample))


def path_widths(source: lance.LanceDataset | lance.LanceFragment, paths: Iterable[str]) -> dict[str, int]:
    """The bytes one value takes at each of the dotted `paths`, as an expression reads it.

    Lance reads of a struct only the part that is named, and finds a name in any case (pylance 15.0.0). A path that names
    no column of the table is left out.
    """
    found = [(path, fields) for path in paths if (fields := _fields_at(source.schema, path))]
    # An alias cannot hold the dot of a path.
    widths = row_width(source, {f"c{at}": ".".join(f"`{field.name}`" for field in fields) for at, (_, fields) in enumerate(found)}).columns
    return {path: widths[f"c{at}"] for at, (path, _) in enumerate(found)}


def holds_a_text(schema: pa.Schema, path: str) -> bool:
    """Whether the dotted `path` names a plain text or binary field, found in any case as `path_widths` finds it."""
    fields = _fields_at(schema, path)
    return bool(fields) and fields[-1].type in _TEXT_TYPES


def columns_named_in(schema: pa.Schema, *expressions: str) -> list[str]:
    """The columns of `schema` whose name occurs in one of the `expressions`, which is every one they read and maybe more."""
    text = "\n".join(expressions).casefold()
    return [name for name in schema.names if name.casefold() in text]


def _fields_at(fields: Iterable[pa.Field], path: str) -> list[pa.Field]:
    """The fields from a column down to the one at `path`, or to the last one that is a struct's; empty for no column."""
    known = list(fields)
    for spelled in (str, str.casefold):
        for field in known:
            name = spelled(field.name)
            if f"{spelled(path)}.".startswith(f"{name}."):
                inner = field.type if pa.types.is_struct(field.type) else ()
                return [field, *_fields_at(inner, path[len(field.name) + 1 :])]
    return []


def _sample(source: lance.LanceDataset | lance.LanceFragment, projection: list[str] | dict[str, str]) -> pa.Table:
    if isinstance(source, lance.LanceFragment):
        # A fragment's own `take` refuses a blob column (pylance 15.0.0).
        return source.scanner(columns=projection, limit=_SAMPLE_ROWS).to_table()
    rows = source.count_rows()
    asked = min(rows, _SAMPLE_ROWS)
    return source.take([at * rows // asked for at in range(asked)], columns=projection)


def _blob_bytes(schema: pa.Schema, sample: pa.Table) -> int:
    """The bytes of the blobs a row of `sample` names."""
    # A scan answers a blob column as a plain struct, so only the table's own schema tells it from a user's.
    blobs = [schema.field(name) for name in sample.column_names if name in schema.names and holds_blob(schema.field(name))]
    named = (found for field in blobs for value in sample.column(field.name).to_pylist() for _, _, found in blob_descriptors(value, field))
    return _each(sum(cast("int", descriptor["size"]) for descriptor in named), sample.num_rows)


def _bytes_of(column: pa.ChunkedArray) -> int:
    # Arrow keeps eight booleans in a byte. Each counts as one, since what an expression makes of a list is counted by the byte.
    return int(column.nbytes) + sum(_booleans_in(chunk) for chunk in column.chunks)


def _booleans_in(values: pa.Array) -> int:
    if pa.types.is_boolean(values.type):
        return len(values)
    if pa.types.is_struct(values.type):
        return sum(_booleans_in(field) for field in values.flatten())
    if pa.types.is_map(values.type):  # pyarrow flattens every other nested type
        return _booleans_in(values.keys) + _booleans_in(values.items)
    if pa.types.is_nested(values.type):
        return _booleans_in(values.flatten())
    return 0


def _each(total: int, rows: int) -> int:
    return -(-total // rows) if rows else 0


def _narrowed(projection: list[str] | dict[str, str], positions: list[int]) -> list[str] | dict[str, str]:
    """`projection` cut down to the columns at `positions`."""
    if isinstance(projection, dict):
        items = list(projection.items())
        return dict(items[position] for position in positions)
    return [projection[position] for position in positions]


def _fixed_width(data_type: pa.DataType) -> int | None:
    """The bytes one value of `data_type` takes in memory, or `None` when that depends on the value."""
    if pa.types.is_fixed_size_list(data_type):
        inner = _fixed_width(data_type.value_type)
        return None if inner is None else inner * int(data_type.list_size)
    if pa.types.is_struct(data_type):
        widths = [_fixed_width(data_type.field(i).type) for i in range(data_type.num_fields)]
        return None if None in widths else sum(w for w in widths if w is not None)
    try:
        return max(1, int(data_type.bit_width) // 8)
    except ValueError:
        return None
