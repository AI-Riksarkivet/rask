"""Encoding a table as an Arrow IPC stream, and decoding a caller's Arrow body safely.

Decode a caller's bytes only through `decode_arrow_body`. A body that pyarrow opens without an error can still read
process memory (an offset past its buffer), abort the process (an offset that decreases), or inflate to many times its
size (pyarrow 25.0.0).
"""

import struct
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager

import pyarrow as pa


#: The media type of an Arrow IPC stream, the `Content-Type` of every catalog write body.
ARROW_STREAM_MEDIA_TYPE = "application/vnd.apache.arrow.stream"

#: The most values one byte can carry, a boolean costing one bit. Types that store nothing per value (null, an empty
#: struct) can declare any count: 224 bytes of nulls declare a million rows.
_VALUES_PER_BYTE = 8

#: What an array counts for beside its values: a quarter of the 2 KB that decoding and writing one takes, however few it
#: holds (pyarrow 26.0.1, pylance 15.0.0).
COUNTED_PER_ARRAY = 512

#: The `MessageHeader` members read below (Arrow format/Message.fbs, apache-arrow-25.0.0).
_DICTIONARY_BATCH = 2
_RECORD_BATCH = 3

#: A compressed buffer's leading int64 when its bytes were left uncompressed (Message.fbs, BodyCompression).
_LEFT_UNCOMPRESSED = -1

#: A `FieldNode` in a `RecordBatch`: length (int64), null_count (int64).
_FIELD_NODE_WIDTH = 16
#: A `Buffer` in a `RecordBatch`: offset into the message body (int64), length (int64).
_BUFFER_WIDTH = 16


class ArrowBodyError(ValueError):
    """Bytes that are not a valid Arrow IPC body.

    The message says what is wrong and never quotes memory the reader refused to read.
    """


class ArrowBodyTooLargeError(ArrowBodyError):
    """An Arrow body over the size limit, as sent or once its compressed buffers inflate."""


def encode_arrow_stream(table: pa.Table) -> bytes:
    """`table` as an Arrow IPC stream. Pass `schema.empty_table()` for a body that carries only a schema."""
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return bytes(sink.getvalue())


def decode_arrow_body(data: bytes, *, max_bytes: int, before_decoding: Callable[[int], None] | None = None) -> pa.Table:
    """A caller's Arrow IPC stream as a table, validated in full. An IPC file is refused.

    The stream must be the whole body: bytes after its end are refused, because the reader would drop them silently.

    Args:
        data: The request body.
        max_bytes: The limit on the body, also once its buffers inflate.
        before_decoding: Called with the bytes the rows take once inflated, before any is. What it raises passes through.

    Raises:
        TypeError: `data` is not bytes, or `max_bytes` is not an int.
        ValueError: `max_bytes` is below 1.
        ArrowBodyTooLargeError: The body is over `max_bytes`, as sent or once inflated.
        ArrowBodyError: The body is not a valid Arrow IPC stream, or declares more values than its bytes can carry.
    """
    _require_bytes(data)
    _require_cap(max_bytes)
    with _refused_as_arrow_body_error():
        size = _size_once_inflated(data, max_bytes=max_bytes)
    if before_decoding is not None:
        before_decoding(size)
    with _refused_as_arrow_body_error():
        source = pa.BufferReader(data)
        table = _validated(pa.ipc.open_stream(source, options=_aligned_as_lance_reads_it()).read_all())
        if (unread := len(data) - source.tell()) > 0:
            raise ArrowBodyError(f"{unread} bytes follow the end of the stream")
        return table


def _size_once_inflated(data: bytes, *, max_bytes: int) -> int:
    """How many bytes a body takes once inflated, its arrays counted too: a batch of one row has one for every column.

    It refuses one over `max_bytes`, a negative count, and more values at a field than the body's bytes can carry.

    It reads only metadata and length prefixes, before any batch is decoded, because decoding is what costs: a 51 KB zstd
    body can take 1.6 GB. Counts are summed per field over every batch, so many small batches do not escape the limit, and
    a negative count is refused because it would cancel another one. Compression is accepted, since lancedb's client always
    compresses. The buffers' declared bytes are summed too: columns may share one stretch of the body, and a writer stores
    each on its own (measured on pyarrow 25.0.0: 1,000 int64 columns naming one buffer read as 1,000 MB from 1.1 MB).
    """
    inflated = len(data)
    if inflated > max_bytes:
        raise ArrowBodyTooLargeError(f"the body is {inflated:,} bytes, over the {max_bytes:,}-byte limit on a body")
    declared: Counter[tuple[int | None, int]] = Counter()
    held = arrays = 0
    for metadata, body in _stream_messages(data):
        carried = _batch_in(metadata)
        if carried is None:
            continue
        dictionary, batch = carried
        growth = 0
        if _offset(metadata, batch, 3) is not None:
            growth = _growth_on_inflating(metadata, batch, memoryview(body if body is not None else b""))
            inflated += growth
            if inflated > max_bytes:
                raise ArrowBodyTooLargeError(f"the body inflates to at least {inflated:,} bytes, over the {max_bytes:,}-byte limit on a body")
        held += _stored_lengths(metadata, batch) + growth
        if held > max_bytes:
            raise ArrowBodyTooLargeError(f"the body's buffers hold at least {held:,} bytes, over the {max_bytes:,}-byte limit on a body")
        ceiling = _VALUES_PER_BYTE * inflated
        rows = _scalar(metadata, batch, 0, fmt="<q")
        nodes = [_read(metadata, "<q", at) for at in _vector(metadata, batch, 1, width=_FIELD_NODE_WIDTH)]
        arrays += len(nodes)
        if (size := max(inflated, held) + arrays * COUNTED_PER_ARRAY) > max_bytes:
            raise ArrowBodyTooLargeError(
                f"the body takes at least {size:,} bytes with its {arrays:,} arrays, one for each column of each record batch, over the {max_bytes:,}-byte"
                " limit on a body; send fewer and larger batches"
            )
        for field, count in ((-1, rows), *enumerate(nodes)):
            if count < 0:
                raise ArrowBodyError(f"a batch declares a negative count ({count})")
            declared[dictionary, field] += count
            if declared[dictionary, field] > ceiling:
                raise ArrowBodyError(
                    f"the body declares {declared[dictionary, field]:,} values at one field, and its {inflated:,} bytes can carry at most"
                    f" {ceiling:,} values: a type that stores data per value costs at least one bit for each"
                )
    return max(inflated, held) + arrays * COUNTED_PER_ARRAY


def _stored_lengths(metadata: bytes, batch: int) -> int:
    """How many bytes a batch's buffers take of its body, each counted whether or not another names the same ones."""
    lengths = [_read(metadata, "<q", at + 8) for at in _vector(metadata, batch, 2, width=_BUFFER_WIDTH)]
    if any(length < 0 for length in lengths):
        raise ArrowBodyError("a batch declares a buffer of negative length")
    return sum(lengths)


def _growth_on_inflating(metadata: bytes, batch: int, body: memoryview) -> int:
    """How many bytes a compressed batch gains when it inflates, read from its buffers' length prefixes."""
    growth = 0
    for at in _vector(metadata, batch, 2, width=_BUFFER_WIDTH):
        offset, stored = _read(metadata, "<q", at), _read(metadata, "<q", at + 8)
        if stored == 0:
            continue
        if stored < 8:
            raise ArrowBodyError(f"a compressed buffer of {stored} bytes has no room for its length prefix")
        declared = _read(body, "<q", offset)
        inflated = stored - 8 if declared == _LEFT_UNCOMPRESSED else declared
        if inflated < 0:
            raise ArrowBodyError(f"a compressed buffer declares a negative length ({declared})")
        growth += inflated - stored
    return growth


def _stream_messages(data: bytes) -> Iterator[tuple[bytes, pa.Buffer | None]]:
    """Each message's metadata and raw body, without inflating any."""
    for message in pa.ipc.MessageReader.open_stream(pa.BufferReader(data)):
        yield message.metadata.to_pybytes(), message.body


def _batch_in(metadata: bytes) -> tuple[int | None, int] | None:
    """The batch a message carries, as its dictionary id (`None` for a record batch) and its position in `metadata`."""
    message = _read(metadata, "<I", 0)
    kind, header = _scalar(metadata, message, 1, fmt="<B"), _offset(metadata, message, 2)
    if header is None:
        return None
    if kind == _RECORD_BATCH:
        return None, header
    if kind == _DICTIONARY_BATCH and (data := _offset(metadata, header, 1)) is not None:
        return _scalar(metadata, header, 0, fmt="<q"), data
    return None


def _read(buffer: bytes | memoryview, fmt: str, at: int) -> int:
    width = struct.calcsize(fmt)
    if not 0 <= at <= len(buffer) - width:
        raise ArrowBodyError("the body's IPC metadata points outside itself")
    return int(struct.unpack_from(fmt, buffer, at)[0])


def _field_at(buffer: bytes, table: int, slot: int) -> int | None:
    """Where field `slot` of the flatbuffer table at `table` is stored, or `None` when it is absent."""
    vtable = table - _read(buffer, "<i", table)
    entry = 4 + 2 * slot
    if entry + 2 > _read(buffer, "<H", vtable):
        return None
    relative = _read(buffer, "<H", vtable + entry)
    return table + relative if relative else None


def _scalar(buffer: bytes, table: int, slot: int, *, fmt: str) -> int:
    """A scalar field. Every one read here defaults to zero when absent (Message.fbs)."""
    at = _field_at(buffer, table, slot)
    return 0 if at is None else _read(buffer, fmt, at)


def _offset(buffer: bytes, table: int, slot: int) -> int | None:
    at = _field_at(buffer, table, slot)
    return None if at is None else at + _read(buffer, "<I", at)


def _vector(buffer: bytes, table: int, slot: int, *, width: int) -> range:
    """The positions of a vector's elements, each `width` bytes, checked to lie inside `buffer`."""
    start = _offset(buffer, table, slot)
    if start is None:
        return range(0)
    count = _read(buffer, "<I", start)
    if count * width > len(buffer) - start - 4:
        raise ArrowBodyError("the body's IPC metadata points outside itself")
    return range(start + 4, start + 4 + count * width, width)


def _aligned_as_lance_reads_it() -> pa.ipc.IpcReadOptions:
    """Read options that put every buffer at a 64-byte boundary, copying only those that are not there already.

    IPC promises 8 bytes, and pylance panics on a buffer below its type's own alignment, such as a decimal128 that pyarrow
    wrote after an int8 column. `Alignment.DataTypeSpecific` does not fix that one (pyarrow 25.0.0, pylance 12.0.0).
    """
    return pa.ipc.IpcReadOptions(ensure_alignment=pa.ipc.Alignment.At64Byte)


def _require_cap(max_bytes: object) -> None:
    """Refuse a bad limit before the body is read, so that it is not reported as the caller's fault."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
        raise TypeError(f"max_bytes is a byte count, got {type(max_bytes).__name__}")
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, got {max_bytes}")


def _require_bytes(data: object) -> None:
    """Refuse anything but bytes, since pyarrow would open a `str` or a path as a file on disk."""
    if not isinstance(data, bytes):
        raise TypeError(f"an Arrow body is decoded from bytes, got {type(data).__name__}")


@contextmanager
def _refused_as_arrow_body_error() -> Generator[None]:
    # Every exception is caught because the caller's bytes choose it: reading a body also runs the deserializer of each
    # registered extension type, and lance's own raises TypeError.
    try:
        yield
    except ArrowBodyError:
        raise
    except Exception as exc:
        raise ArrowBodyError(str(exc)) from exc


def _validated(table: pa.Table) -> pa.Table:
    # A plain `validate()` accepts decreasing offsets and strings that are not UTF-8.
    table.validate(full=True)
    _decode_metadata(table.schema.metadata, "the schema's metadata")
    for index, field in enumerate(table.schema):
        _decode_field(field, f"column {index}")
    return table


def _decode_field(field: pa.Field, where: str) -> None:
    """Refuse a name or metadata that is not UTF-8, in `field` and every field nested in it.

    `validate(full=True)` checks only the names of top-level columns. `where` names the field by its position, because its
    own name may be what is refused.
    """
    try:
        name = field.name
    except UnicodeDecodeError as exc:
        raise ArrowBodyError(f"the name of {where} is not UTF-8") from exc
    _decode_metadata(field.metadata, f"the metadata of {where} ({name!r})")
    data_type = field.type
    while isinstance(data_type, (pa.DictionaryType, pa.BaseExtensionType)):
        data_type = data_type.value_type if isinstance(data_type, pa.DictionaryType) else data_type.storage_type
    for index in range(data_type.num_fields):
        _decode_field(data_type.field(index), f"child {index} of {where} ({name!r})")


def _decode_metadata(metadata: dict[bytes, bytes] | None, where: str) -> None:
    for key, value in (metadata or {}).items():
        try:
            key.decode("utf-8")
            value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ArrowBodyError(f"{where} holds a key or value that is not UTF-8") from exc


__all__ = [
    "ARROW_STREAM_MEDIA_TYPE",
    "COUNTED_PER_ARRAY",
    "ArrowBodyError",
    "ArrowBodyTooLargeError",
    "decode_arrow_body",
    "encode_arrow_stream",
]
