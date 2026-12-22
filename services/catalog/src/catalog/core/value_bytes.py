"""Encodes the values of an Arrow column as bytes that are equal exactly when the values are.

Each value is a validity byte, then its own bytes. A float is compared bit for bit, so a NaN equals itself and `-0.0`
differs from `0.0`. Compare only columns of one type.
"""

from collections.abc import Sequence
from typing import Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from lance_namespace import InvalidInputError


__all__ = ["encoded", "encoded_rows", "kernel"]


_VALID: Final = pa.scalar(b"\x01", pa.large_binary())
_NULL: Final = pa.scalar(b"\x00", pa.large_binary())
_EMPTY: Final = pa.scalar(b"", pa.large_binary())


def encoded_rows(columns: Sequence[pa.Array | pa.ChunkedArray], length: int) -> pa.Array:
    """Encode each of `length` rows as its values in the order of `columns`, in one `large_binary` array.

    Raises:
        InvalidInputError: The encoding does not cover the type of a column.
    """
    return _joined([encoded(column) for column in columns], length)


def encoded(array: pa.Array | pa.ChunkedArray) -> pa.Array:
    """Encode each value of `array`, a null included, as a `large_binary` array that holds no null."""
    if isinstance(array, pa.ChunkedArray):
        array = array.combine_chunks()
    if isinstance(array, pa.ExtensionArray):
        array = array.storage
    if isinstance(array, pa.DictionaryArray):
        array = array.dictionary_decode()
    valid = kernel("is_valid", array)
    value = kernel("if_else", valid, _value_bytes(array), _EMPTY)
    return kernel("binary_join_element_wise", kernel("if_else", valid, _VALID, _NULL), value, _EMPTY)


def kernel(name: str, *arguments: pa.Array | pa.Scalar) -> pa.Array:
    """Call an Arrow compute kernel by name. pyarrow generates its functions at import, so a type checker sees none."""
    return pc.call_function(name, list(arguments))


def _joined(parts: list[pa.Array], length: int) -> pa.Array:
    """Join the parts of each row."""
    if not parts:
        return pa.array([b""] * length, pa.large_binary())
    if len(parts) == 1:
        return parts[0]
    return kernel("binary_join_element_wise", *parts, _EMPTY)


def _fixed(array: pa.Array, width: int) -> pa.Array:
    return array.view(pa.binary(width)).cast(pa.large_binary())


def _value_bytes(array: pa.Array) -> pa.Array:
    kind = array.type
    if pa.types.is_null(kind):
        return pa.nulls(len(array), pa.large_binary())
    if pa.types.is_boolean(kind):
        return _fixed(array.cast(pa.uint8()), 1)
    if pa.types.is_fixed_size_binary(kind):
        return array.cast(pa.large_binary())
    if pa.types.is_string(kind) or pa.types.is_large_string(kind) or pa.types.is_string_view(kind):
        return _length_prefixed(array.cast(pa.large_string()).cast(pa.large_binary()))
    if pa.types.is_binary(kind) or pa.types.is_large_binary(kind) or pa.types.is_binary_view(kind):
        return _length_prefixed(array.cast(pa.large_binary()))
    if pa.types.is_struct(kind):
        return _joined([encoded(field) for field in array.flatten()], len(array))
    if pa.types.is_fixed_size_list(kind) and _fixed_width(kind.value_type):
        return _fixed_size_list_bytes(array)
    if pa.types.is_list(kind) or pa.types.is_large_list(kind) or pa.types.is_fixed_size_list(kind) or pa.types.is_map(kind):
        return _list_bytes(array)
    if _fixed_width(kind):
        return _fixed(array, kind.bit_width // 8)
    raise InvalidInputError(f"commit refused: the values of a column of type {kind} cannot be compared")


def _fixed_width(kind: pa.DataType) -> bool:
    """Whether each value takes the same number of whole bytes in the data buffer. A boolean takes a bit.

    pyarrow raises `ValueError` for the `bit_width` of a type that is neither primitive nor decimal.
    """
    if not (pa.types.is_primitive(kind) or pa.types.is_decimal(kind)) or pa.types.is_boolean(kind):
        return False
    bits = int(kind.bit_width)
    return bits > 0 and bits % 8 == 0


def _fixed_size_list_bytes(array: pa.Array) -> pa.Array:
    """Encode each list as a validity byte per element, then the elements' bytes, a null one as zeros.

    Vectors have this type, so all their bytes are taken from the data buffer at once, not value by value.
    """
    kind = array.type
    size, width = kind.list_size, kind.value_type.bit_width // 8
    rows = len(array)
    child = array.values.slice(array.offset * size, rows * size)
    data = np.frombuffer(child.buffers()[1], dtype=np.uint8)[child.offset * width : (child.offset + len(child)) * width].reshape(rows, size * width)
    valid = kernel("is_valid", child).to_numpy(zero_copy_only=False).reshape(rows, size)
    if not valid.all():
        data = np.where(np.repeat(valid, width, axis=1), data, 0).astype(np.uint8)
    encoded_lists = np.ascontiguousarray(np.concatenate([valid.astype(np.uint8), data], axis=1))
    return pa.Array.from_buffers(pa.binary(size * (width + 1)), rows, [None, pa.py_buffer(encoded_lists.tobytes())]).cast(pa.large_binary())


def _length_prefixed(as_bytes: pa.Array) -> pa.Array:
    return kernel("binary_join_element_wise", _fixed(kernel("binary_length", as_bytes).cast(pa.int64()), 8), as_bytes, _EMPTY)


def _list_bytes(array: pa.Array) -> pa.Array:
    """Encode each list, or each map as a list of its entries, as its length, then its elements."""
    if pa.types.is_map(array.type):
        array = array.view(pa.list_(pa.struct([array.type.key_field, array.type.item_field])))
    lengths = kernel("list_value_length", array).fill_null(0).cast(pa.int64())
    elements = encoded(kernel("list_flatten", array))
    offsets = pa.array(np.concatenate([[0], np.cumsum(lengths.to_numpy(zero_copy_only=False))]).astype(np.int64))
    per_row = kernel("binary_join", pa.LargeListArray.from_arrays(offsets, elements), _EMPTY)
    return kernel("binary_join_element_wise", _fixed(lengths, 8), per_row, _EMPTY)
