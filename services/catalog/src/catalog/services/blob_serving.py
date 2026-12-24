"""Reads one blob payload, or a byte range of it, with the range semantics of RFC 9110.

A payload may be many gigabytes, so it is streamed in chunks and never held whole.
"""

from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING
from urllib.parse import quote

import lance
import pyarrow as pa
from lance_namespace import (
    InvalidInputError,
    TableColumnNotFoundError,
    TableNotFoundError,
    TableVersionNotFoundError,
)
from pydantic import BaseModel, ConfigDict, Field

from catalog.core import blobs
from catalog.services.table_claims import DoorTable
from lakehouse.storage.options import StorageOptions


if TYPE_CHECKING:
    from lance.lance.schema import LanceField


#: The most of a payload one response holds in memory, in bytes.
_BLOB_CHUNK_BYTES = 8 * 1024 * 1024


class BlobStream(BaseModel):
    """The window of one blob payload to serve, and the reader that streams it.

    Attributes:
        version: The table version the read resolved.
        size: The size of the whole payload, in bytes.
        start: The first byte of the window.
        length: The number of bytes in the window.
        etag: The strong validator of this version, column and row.
        ranged: Whether the window answers a range request.
        satisfiable: `False` when the requested range holds no byte of the payload.
        null: Whether the row holds no value. An empty payload is not null.
        handle: The payload `chunks` reads.
        dataset: The dataset that owns `handle`, held so that it is not collected while the response streams.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    version: int
    size: int
    start: int
    length: int
    etag: str
    ranged: bool
    satisfiable: bool
    null: bool = False
    handle: lance.BlobFile | None = Field(default=None, exclude=True)
    dataset: lance.LanceDataset | None = Field(default=None, exclude=True)

    @property
    def end(self) -> int:
        """The last byte of the window, inclusive. Meaningless when `length` is 0."""
        return self.start + self.length - 1

    def chunks(self) -> Iterator[bytes]:
        """Yield the window in pieces of at most `_BLOB_CHUNK_BYTES`.

        Each piece is a blocking read. Keep this a plain generator: `StreamingResponse` runs one in a threadpool, and would
        run an async one on the event loop.
        """
        if self.handle is None:
            return
        offset, remaining = self.start, self.length
        while remaining > 0:
            step = min(_BLOB_CHUNK_BYTES, remaining)
            yield self.handle.read_range(offset, step)
            offset += step
            remaining -= step


def read_blob(
    table: DoorTable,
    so: StorageOptions,
    *,
    column: str,
    row: int,
    version: int | None = None,
    range_spec: tuple[int | None, int | None] | None = None,
    if_range: str | None = None,
) -> BlobStream:
    """Resolve one blob payload, or a byte range of it, to the window to serve.

    A null row answers `null` whatever the range. Any range of an empty payload is unsatisfiable.

    Args:
        table: The table the door resolved.
        so: The store options to open it with.
        column: The blob column, or the path of a blob inside structs. A name that holds a dot is written in backticks.
        row: The row's position, from 0.
        version: The version to read, or `None` for the latest.
        range_spec: The parsed `Range` header: `(first, last)` with `last` inclusive, `(first, None)` to the end, or
            `(None, n)` for the final `n` bytes.
        if_range: The raw `If-Range` header. When it is not this read's etag the range is ignored and the whole payload
            served, so that a download resumed after an overwrite never joins bytes of two versions.

    Raises:
        TableColumnNotFoundError: The table has no such column.
        InvalidInputError: The column holds no blobs, or holds them in a list, or `row` is past the end.
        TableVersionNotFoundError: The table has no such version.
        TableNotFoundError: The table's location holds no dataset.
    """
    dataset = _open_served(table, so, version=version)
    _require_a_blob_field(dataset, column)
    rows = dataset.count_rows()
    if row >= rows:
        raise InvalidInputError(f"row {row} is out of range (table has {rows} rows)")
    served = int(dataset.version)
    # A header carries ASCII only, and an etag no quote.
    etag = f'"{served}-{quote(column, safe="")}-{row}"'
    if if_range is not None and if_range.strip() != etag:
        range_spec = None
    files = dataset.take_blobs(column, indices=[row])
    # pylance answers `None` for a null row, and a `BlobFile` of size 0 for an empty payload.
    if not files or files[0] is None:
        return BlobStream(version=served, size=0, start=0, length=0, etag=etag, ranged=False, satisfiable=True, null=True)
    handle = files[0]
    size: int = handle.size()

    whole = BlobStream(
        version=served,
        size=size,
        start=0,
        length=size,
        etag=etag,
        ranged=False,
        satisfiable=True,
        handle=handle,
        dataset=dataset,
    )
    if range_spec is None:
        return whole
    return _ranged(whole, range_spec)


def _require_a_blob_field(dataset: lance.LanceDataset, column: str) -> None:
    """Refuse a `column` that names no blob field: a column, or a field inside structs by its path as Lance reads one.

    Raises:
        TableColumnNotFoundError: Nothing has that name.
        InvalidInputError: It holds no blobs, or holds them in a list, where a row has more than one.
    """
    named = dataset.lance_schema.field(column)
    if named is None:
        raise TableColumnNotFoundError(f"column {column!r} does not exist; a name that holds a dot is written in backticks, as in shot.`a.b`")
    route = _route_to(named.id(), dataset.lance_schema.fields(), list(dataset.schema))
    if any(blobs.holds_blob(item) for field in route if not pa.types.is_struct(field.type) for item in blobs.nested_fields(field)):
        raise InvalidInputError(
            f"column {column!r} holds its blobs in a list, and this door serves one blob a row; read them with Lance, on storage "
            'credentials for the table and `blob_handling="all_binary"`'
        )
    if not route or not blobs.is_blob_field(route[-1]):
        raise InvalidInputError(f"column {column!r} is not a blob column")


def _route_to(field_id: int, fields: Sequence[LanceField], declared: Sequence[pa.Field]) -> list[pa.Field]:
    """The Arrow fields from a column down to the one Lance numbers `field_id`, or none where that lies inside a blob."""
    for field, arrow in zip(fields, declared, strict=False):
        if field.id() == field_id:
            return [arrow]
        if beneath := _route_to(field_id, field.children(), blobs.nested_fields(arrow)):
            return [arrow, *beneath]
    return []


def _open_served(table: DoorTable, so: StorageOptions, *, version: int | None) -> lance.LanceDataset:
    """The dataset at `version`, or at its latest. A version or dataset that is not there is a 404."""
    try:
        return table.open(so, version=version)
    except ValueError as exc:
        # Lance raises a bare `ValueError` both for a missing version, naming its manifest's path, and for a location with
        # no dataset. Any other `ValueError` stays a 500.
        message = str(exc).lower()
        if version is not None and "_versions/" in message and ".manifest" in message:
            raise TableVersionNotFoundError(f"table version {version} was not found") from exc
        if "dataset at path" in message and "not found" in message:
            raise TableNotFoundError("table has no readable dataset at its declared location") from exc
        raise


def _ranged(whole: BlobStream, range_spec: tuple[int | None, int | None]) -> BlobStream:
    """The window `range_spec` asks of the `whole` payload, cut at its end, or unsatisfiable when it starts past it."""
    served, size, etag = whole.version, whole.size, whole.etag
    first, last = range_spec
    if first is None:  # The final `last` bytes.
        if last is None or last <= 0 or size == 0:
            return BlobStream(version=served, size=size, start=0, length=0, etag=etag, ranged=True, satisfiable=False)
        start = max(size - last, 0)
        end = size - 1
    else:
        if first >= size:
            return BlobStream(version=served, size=size, start=0, length=0, etag=etag, ranged=True, satisfiable=False)
        start = first
        end = size - 1 if last is None else min(last, size - 1)
    return whole.model_copy(update={"start": start, "length": end - start + 1, "ranged": True})
