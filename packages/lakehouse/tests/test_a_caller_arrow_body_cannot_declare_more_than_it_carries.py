"""A caller's Arrow body cannot declare more than its bytes carry, nor inflate past the door's body cap.

A stored value costs at least one bit, so a body carries at most eight values per inflated byte. Nulls and columnless
batches store nothing per value: 224 bytes can declare a million rows, and reading them grows the process by gigabytes.
Compressed bodies stay accepted, because lancedb's remote client compresses every create and insert.
"""

import struct
from typing import cast

import pyarrow as pa
import pytest

from lakehouse.arrow_ipc import ArrowBodyError, ArrowBodyTooLargeError, decode_arrow_body
from tests.measured_pools import measured_pool


#: A cap far above every body below unless a test says otherwise.
_LIMIT = 64 * 1024 * 1024


def _stream(table: pa.Table, compression: str | None = None) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema, options=pa.ipc.IpcWriteOptions(compression=compression)) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def _one_column(array: pa.Array) -> bytes:
    return _stream(pa.table({"c": array}))


def _no_columns(rows: int) -> pa.Table:
    return pa.Table.from_batches([pa.RecordBatch.from_struct_array(pa.StructArray.from_buffers(pa.struct([]), rows, [None]))])


def _rewritten(body: bytes, old: int, new: int) -> bytes:
    assert body.count(struct.pack("<q", old)) == 1, f"{old} is not unique in the body"
    return body.replace(struct.pack("<q", old), struct.pack("<q", new))


DECLARING_MORE = [
    pytest.param(_stream(_no_columns(10**6)), id="a-batch-with-no-columns"),
    pytest.param(_one_column(pa.LargeListArray.from_arrays(pa.array([0, 10**6], pa.int64()), pa.nulls(10**6))), id="one-row-listing-a-million-nulls"),
    pytest.param(_one_column(pa.DictionaryArray.from_arrays(pa.array([0], pa.int8()), pa.nulls(10**6))), id="a-dictionary-of-a-million-nulls"),
    pytest.param(_stream(pa.Table.from_batches([pa.record_batch({"c": pa.nulls(10**4)})] * 1000)), id="many-batches-each-within-the-bound-alone"),
]


@pytest.mark.parametrize("body", DECLARING_MORE)
def test_a_body_declaring_more_values_than_its_bytes_carry_is_refused(body: bytes) -> None:
    with pytest.raises(ArrowBodyError, match="can carry at most"):
        decode_arrow_body(body, max_bytes=_LIMIT)


def test_a_batch_declaring_a_negative_length_is_refused() -> None:
    """Read as zero rows, a negative length would cancel another batch's count in the sum the bound is taken over."""
    with pytest.raises(ArrowBodyError, match="negative"):
        decode_arrow_body(_rewritten(_stream(_no_columns(12345)), 12345, -1), max_bytes=_LIMIT)


_TEXT = pa.table({"s": ["x" * 100_000] * 10})
_LIMIT_BELOW_INFLATED = _TEXT.nbytes // 2
#: Sent as about 550 kB, its 10,000 arrays take ten megabytes.
_ONE_ROW_BATCHES = pa.Table.from_batches([pa.record_batch({f"c{column}": pa.array([1], pa.int8()) for column in range(100)})] * 100)


@pytest.mark.parametrize(
    ("body", "limit"),
    [
        pytest.param(_stream(_TEXT), _LIMIT_BELOW_INFLATED, id="by-its-bytes"),
        pytest.param(_stream(_ONE_ROW_BATCHES), 1 << 20, id="by-its-arrays"),
    ],
)
def test_an_uncompressed_body_over_the_limit_is_refused(body: bytes, limit: int) -> None:
    with pytest.raises(ArrowBodyTooLargeError, match=r"over the .*-byte limit"):
        decode_arrow_body(body, max_bytes=limit)


def test_columns_sharing_one_buffer_are_held_to_what_they_declare_together() -> None:
    """Each column is within the bound alone: 50 of them name one 80 KB buffer, and a writer stores 4 MB."""
    columns, size = 50, 80_000
    honest = _stream(pa.table({f"c{i}": pa.array([i] * (size // 8), pa.int64()) for i in range(columns)}))
    end = len(honest) - len(b"\xff\xff\xff\xff\0\0\0\0")
    body = honest[: end - (columns - 1) * size] + honest[end:]
    body = _rewritten(body, columns * size, size)
    for column in range(1, columns):
        # A column's validity buffer, which holds nothing, then its values.
        body = body.replace(struct.pack("<4q", column * size, 0, column * size, size), struct.pack("<4q", 0, 0, 0, size))

    # Its 50 arrays count for a little themselves.
    assert decode_arrow_body(body, max_bytes=columns * size + 64 * 1024).nbytes == columns * size

    with pytest.raises(ArrowBodyTooLargeError, match=f"buffers hold at least {columns * size:,} bytes"):
        decode_arrow_body(body, max_bytes=columns * size - 1)


def test_a_compressed_buffer_declaring_a_negative_length_is_refused() -> None:
    """Summed with its neighbours, a negative inflated length would cancel another buffer's growth under the limit."""
    body = _stream(pa.table({"s": ["x" * 1003]}), "zstd")
    prefix = body.rindex(struct.pack("<q", 1003))  # the values buffer's; the offsets buffer ends in 1003 too

    with pytest.raises(ArrowBodyError, match="negative"):
        decode_arrow_body(body[:prefix] + struct.pack("<q", -2) + body[prefix + 8 :], max_bytes=_LIMIT)


def test_a_buffer_left_uncompressed_in_a_compressed_body_is_read() -> None:
    """Arrow's `-1` prefix marks a buffer stored as is; apache-arrow JS writes it for every buffer compression did not shrink."""
    table = pa.table({"v": pa.array([12345678], pa.int64())})
    raw = struct.pack("<q", 12345678)
    frame = pa.Codec("zstd").compress(raw).to_pybytes()
    body = _stream(table, "zstd")
    compressed = struct.pack("<q", len(raw)) + frame
    assert body.count(compressed) == 1 and len(frame) > len(raw), "the values buffer is not where this test rewrites it"
    as_is = struct.pack("<q", -1) + raw + b"\0" * (len(frame) - len(raw))

    assert decode_arrow_body(body.replace(compressed, as_is), max_bytes=_LIMIT).equals(table)


@pytest.mark.parametrize("compression", [pytest.param(None, id="uncompressed"), "lz4"])
def test_an_honest_body_at_its_densest_is_decoded(compression: str | None) -> None:
    """A boolean is one bit per value, the densest a stored value gets; compressed, it is judged by what it inflates to."""
    table = pa.table({"b": pa.array([True, False] * 50_000)})
    assert decode_arrow_body(_stream(table, compression), max_bytes=_LIMIT).equals(table)


def test_a_body_refused_for_its_size_is_refused_before_anything_inflates() -> None:
    # A pool of its own: an earlier test's peak in the shared pool would hide this one's.
    body = _stream(pa.table({"s": ["x" * (16 * 1024 * 1024)] * 3}), "lz4")
    with measured_pool() as pool, pytest.raises(ArrowBodyTooLargeError):
        decode_arrow_body(body, max_bytes=1024 * 1024)

    assert pool.max_memory() < 1024 * 1024, f"the refusal allocated {pool.max_memory():,} bytes of a 48 MiB inflation first"


@pytest.mark.parametrize(
    ("cap", "raised"),
    [pytest.param(True, TypeError, id="a-bool"), pytest.param(0, ValueError, id="zero")],
)
def test_a_misconfigured_cap_is_the_doors_error_not_the_bodys(cap: object, raised: type[Exception]) -> None:
    """A cap that is not a positive byte count is a wiring fault, and must not answer 400 blaming the body."""
    with pytest.raises(raised):
        decode_arrow_body(_stream(pa.table({"v": [1]})), max_bytes=cast("int", cap))
