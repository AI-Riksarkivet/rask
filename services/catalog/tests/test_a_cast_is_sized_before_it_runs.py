"""`bytes_after_cast` bounds what an insert's cast to the table's types allocates, without running it.

The estimate is held to the body cap. One that is too low is a way past the cap, and one far too high refuses a small insert.
"""

import pyarrow as pa
import pytest

from catalog.services.cast_size import bytes_after_cast
from tests.shared_views import shared_views


_ROWS = 10_000
_ONE_LONG_VALUE = pa.DictionaryArray.from_arrays(pa.array([0] * _ROWS, pa.int8()), pa.array(["x" * 1000]))
_ONE_LONG_VIEW = shared_views("x" * 1000, _ROWS)
_ONE_EACH = pa.array(range(_ROWS + 1), pa.int32())

REALISTIC = [
    pytest.param(
        pa.DictionaryArray.from_arrays(pa.array([0] * (_ROWS - 10) + [1] * 10, pa.int32()), pa.array(["a", "y" * 5000], pa.large_string())),
        pa.string(),
        id="a-dictionary-whose-long-value-is-rare",
    ),
    pytest.param(pa.DictionaryArray.from_arrays(pa.array([0, None] * (_ROWS // 2), pa.int8()), pa.array(["q" * 300])), pa.large_string(), id="null-indices"),
    pytest.param(pa.DictionaryArray.from_arrays(pa.array([1] * _ROWS, pa.int8()), pa.array([5, 7], pa.int64())), pa.int64(), id="a-fixed-width-dictionary"),
    pytest.param(pa.nulls(_ROWS), pa.int64(), id="nulls-given-a-width"),
    pytest.param(pa.array(["abc"] * _ROWS), pa.large_string(), id="wider-offsets"),
    pytest.param(
        pa.ListArray.from_arrays(pa.array([0, _ROWS // 2, _ROWS], pa.int32()), _ONE_LONG_VALUE), pa.list_(pa.string()), id="a-dictionary-inside-a-list"
    ),
    pytest.param(pa.StructArray.from_arrays([_ONE_LONG_VALUE], ["d"]), pa.struct([("d", pa.string())]), id="a-dictionary-inside-a-struct"),
    pytest.param(_ONE_LONG_VIEW, pa.string(), id="views-of-one-value"),
    pytest.param(
        pa.ListArray.from_arrays(_ONE_EACH, _ONE_LONG_VIEW, mask=pa.array([True] * _ROWS)), pa.list_(pa.string()), id="views-beneath-lists-that-are-null"
    ),
    pytest.param(
        pa.MapArray.from_arrays(_ONE_EACH, pa.array(["k"] * _ROWS), _ONE_LONG_VIEW),
        pa.list_(pa.struct([pa.field("key", pa.string(), nullable=False), pa.field("value", pa.string())])),
        id="a-map-of-views-made-a-list",
    ),
    pytest.param(pa.DictionaryArray.from_arrays(_ONE_EACH.slice(0, _ROWS), _ONE_LONG_VIEW), pa.dictionary(pa.int32(), pa.string()), id="a-dictionary-of-views"),
    pytest.param(pa.ExtensionArray.from_storage(pa.opaque(_ONE_LONG_VALUE.type, "a", "b"), _ONE_LONG_VALUE), pa.string(), id="an-extension-over-a-dictionary"),
    pytest.param(_ONE_LONG_VIEW, pa.opaque(pa.string(), "a", "b"), id="views-made-an-extension"),
    pytest.param(pa.array([b"x" * 1000] * _ROWS, pa.binary(1000)), pa.binary(), id="bytes-of-a-fixed-width"),
    pytest.param(pa.nulls(_ROWS), pa.list_(pa.float32(), 100), id="nulls-made-vectors"),
    pytest.param(
        pa.array([[[0.0] * 100], *[[None]] * (_ROWS - 1)], pa.list_(pa.list_(pa.float32()))),
        pa.list_(pa.list_(pa.float32(), 100)),
        id="null-lists-in-lists-made-vectors",
    ),
    pytest.param(
        pa.array([[{"a": ["x" * 1000]}]] + [None] * (_ROWS - 1), pa.list_(pa.struct([("a", pa.list_(pa.string()))]))),
        pa.list_(pa.struct([("a", pa.list_(pa.string()))]), 1),
        id="null-lists-filled-with-a-long-value",
    ),
    pytest.param(
        pa.StructArray.from_arrays([pa.array([1] * _ROWS, pa.int8())], ["a"]), pa.struct([("a", pa.int8()), ("b", pa.int64())]), id="a-field-the-struct-lacks"
    ),
]


@pytest.mark.parametrize(("array", "target"), REALISTIC)
def test_a_realistic_cast_is_sized_at_what_it_allocates(array: pa.Array, target: pa.DataType) -> None:
    estimate, allocated = bytes_after_cast(pa.chunked_array([array]), target), array.cast(target).nbytes

    assert estimate >= allocated, f"under-counted: {estimate:,} estimated, {allocated:,} allocated"
    assert estimate <= 1.5 * allocated + 64 * 1024, f"so loose it refuses honest inserts: {estimate:,} estimated, {allocated:,} allocated"


@pytest.mark.parametrize(
    ("array", "target", "allocated"),
    [
        pytest.param(
            pa.array(range(_ROWS), pa.int64()), pa.string(), pa.array(range(_ROWS), pa.int64()).cast(pa.string()).nbytes, id="numbers-written-as-text"
        ),
        pytest.param(
            pa.ListViewArray.from_arrays(pa.array([0] * 100, pa.int32()), pa.array([1000] * 100, pa.int32()), pa.array([1] * 1000, pa.int8())),
            pa.list_(pa.int8()),
            100 * 1000,
            id="a-list-view-referencing-one-range-from-every-row",
        ),
        pytest.param(
            pa.ListViewArray.from_arrays(pa.array([0] * 100, pa.int32()), pa.array([10] * 100, pa.int32()), shared_views("x" * 1000, 10)),
            pa.list_(pa.string()),
            100 * 10 * 1000,
            id="a-list-view-of-views",
        ),
    ],
)
def test_a_rare_cast_is_never_under_counted(array: pa.Array, target: pa.DataType, allocated: int) -> None:
    """`allocated` is what the cast writes: a list view's 100 rows each reference the same 1,000 one-byte elements."""
    assert bytes_after_cast(pa.chunked_array([array]), target) >= allocated
