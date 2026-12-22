"""What casting insert rows to a table's column types would allocate, computed before the cast runs.

Decoding a dictionary writes its value once per row that references it, so a 656-byte insert can cast to a gigabyte. Every
figure is an upper bound, so a cast over the door's cap is never let through.
"""

import pyarrow as pa
import pyarrow.compute as pc


#: The most text a cast writes for one fixed-width value. A decimal256 and a zoned timestamp are both shorter.
_TEXT_BYTES_PER_VALUE = 96
#: The wider of the two offset widths a variable-width result may have.
_OFFSET_BYTES = 8


def bytes_after_cast(column: pa.ChunkedArray, target: pa.DataType) -> int:
    """An upper bound, in bytes, on what casting `column` to `target` allocates."""
    return sum(_array_bytes(chunk, target) for chunk in column.chunks)


def _array_bytes(array: pa.Array, target: pa.DataType) -> int:
    rows = len(array)
    held = int(array.nbytes)
    validity = (rows + 7) // 8
    source = array.type
    if pa.types.is_dictionary(source) and not pa.types.is_dictionary(target):
        return validity + _gathered_bytes(array, target)
    if pa.types.is_dictionary(target) or pa.types.is_null(target):
        # A dictionary holds at most the values it was made from and one index per row.
        return 0 if pa.types.is_null(target) else held + _OFFSET_BYTES * rows
    if _is_fixed_width(target):
        return validity + (rows * int(target.bit_width) + 7) // 8
    offsets = _OFFSET_BYTES * (rows + 1)
    if _is_binary_like(target):
        return validity + offsets + (held if _is_binary_like(source) else rows * _TEXT_BYTES_PER_VALUE)
    if pa.types.is_struct(target) and isinstance(array, pa.StructArray):
        names = {field.name for field in source}
        return validity + sum(_array_bytes(array.field(field.name), field.type) for field in target if field.name in names)
    if pa.types.is_map(target) and isinstance(array, pa.MapArray):
        return validity + offsets + _array_bytes(array.keys, target.key_type) + _array_bytes(array.items, target.item_type)
    if _is_list_like(target) and _is_list_like(source):
        return validity + offsets + _elements_bytes(array, target.value_type)
    return held


def _elements_bytes(array: pa.Array, value_type: pa.DataType) -> int:
    """The elements of a list as `value_type`.

    Many rows of a list view may reference one range of elements, so every reference is counted, each at the cost of the
    largest element.
    """
    if pa.types.is_list_view(array.type) or pa.types.is_large_list_view(array.type):
        referenced = _figure("sum", _call("list_value_length", array))
        return referenced * _widest(array.values, value_type) if len(array.values) else 0
    return _array_bytes(array.flatten(), value_type)


def _widest(values: pa.Array, target: pa.DataType) -> int:
    """The most any one of `values` costs as `target`. For a nested type it answers the cost of the whole array.

    Finding the largest nested value would take a Python loop as long as the caller's array.
    """
    if _is_fixed_width(target):
        return (int(target.bit_width) + 7) // 8 + 1
    if _is_binary_like(target) and _is_binary_like(values.type):
        return _figure("max", _call("binary_length", values)) + _OFFSET_BYTES + 1
    return _array_bytes(values, target)


def _gathered_bytes(array: pa.DictionaryArray, target: pa.DataType) -> int:
    """A dictionary decoded to `target`: each value's size, once per row that references it."""
    rows = len(array)
    if _is_fixed_width(target):
        return (rows * int(target.bit_width) + 7) // 8
    counts = array.indices.value_counts()
    present = counts.field("values").is_valid()
    referenced, times = counts.field("values").filter(present), counts.field("counts").filter(present)
    values = array.dictionary
    if _is_binary_like(target) and _is_binary_like(values.type):
        lengths = _call("binary_length", values).cast(pa.int64()).take(referenced)
        return _OFFSET_BYTES * (rows + 1) + _figure("sum", _call("multiply", lengths, times))
    return rows * _widest(values, target)


def _call(name: str, *arguments: pa.Array) -> pa.Array | pa.Scalar:
    """Call a pyarrow compute function by name, since the type checker cannot see the functions the module generates."""
    return pc.call_function(name, list(arguments))


def _figure(name: str, array: pa.Array) -> int:
    """The number the aggregate `name` gives for `array`, or 0 when there is no value to aggregate."""
    return int(_call(name, array).as_py() or 0)


def _is_fixed_width(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_boolean(data_type)
        or pa.types.is_integer(data_type)
        or pa.types.is_floating(data_type)
        or pa.types.is_decimal(data_type)
        or pa.types.is_temporal(data_type)
        or pa.types.is_fixed_size_binary(data_type)
    )


def _is_binary_like(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_string(data_type)
        or pa.types.is_large_string(data_type)
        or pa.types.is_binary(data_type)
        or pa.types.is_large_binary(data_type)
        or pa.types.is_string_view(data_type)
        or pa.types.is_binary_view(data_type)
    )


def _is_list_like(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_list(data_type)
        or pa.types.is_large_list(data_type)
        or pa.types.is_fixed_size_list(data_type)
        or pa.types.is_list_view(data_type)
        or pa.types.is_large_list_view(data_type)
    )
