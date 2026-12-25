"""What rows take as a table's column types, computed before a cast or Lance writes them out.

Many rows can name one value: decoding a dictionary writes it once per row, so a 656-byte insert can cast to a gigabyte.
Every figure is an upper bound, so rows over the door's cap are never let through.
"""

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc


#: The most text a cast writes for one fixed-width value. A decimal256 and a zoned timestamp are both shorter.
_TEXT_BYTES_PER_VALUE = 96
#: The wider of the two offset widths a variable-width result may have.
_OFFSET_BYTES = 8
#: The int32s of a view in Arrow's layout, of which the first is the value's length.
_INTS_PER_VIEW = 4


def bytes_after_cast(column: pa.ChunkedArray, target: pa.DataType) -> int:
    """An upper bound, in bytes, on what casting `column` to `target` allocates.

    Every row counts for a value of its own, so for the column's own type it is what the column takes written out.
    """
    return sum(_array_bytes(chunk, target) for chunk in column.chunks)


def bytes_in_rows(column: pa.ChunkedArray) -> int:
    """The bytes `column` takes as Lance writes it: a view's value once for each row that names it (pylance 15.0.0).

    Lance keeps a dictionary as it is, and refuses list views and run-end encoded columns.
    """
    return bytes_after_cast(column, column.type) if _holds_a_view(column.type) else int(column.nbytes)


def arrays_in(data_type: pa.DataType) -> int:
    """How many arrays one chunk of `data_type` is: its own, those of every field nested in it, and a dictionary's values."""
    while isinstance(data_type, pa.BaseExtensionType):
        data_type = data_type.storage_type
    if isinstance(data_type, pa.DictionaryType):
        return 1 + arrays_in(data_type.value_type)
    return 1 + sum(arrays_in(data_type.field(index).type) for index in range(data_type.num_fields))


def value_lengths(values: pa.Array) -> pa.Array:
    """The length in bytes of each text or binary value, null for a null."""
    if not _is_view(values.type):
        return _call("binary_length", values)
    if not len(values):
        return pa.array([], pa.int32())
    # `binary_length` takes no view (pyarrow 26.0.1).
    end = values.offset + len(values)
    views = np.frombuffer(values.buffers()[1], np.dtype("<i4"), count=end * _INTS_PER_VIEW)
    return pa.array(views[values.offset * _INTS_PER_VIEW :: _INTS_PER_VIEW], mask=values.is_null().to_numpy(zero_copy_only=False))


def _array_bytes(array: pa.Array, target: pa.DataType) -> int:
    while isinstance(array, pa.ExtensionArray):
        array = array.storage
    while isinstance(target, pa.BaseExtensionType):
        target = target.storage_type
    rows = len(array)
    held = int(array.nbytes)
    validity = (rows + 7) // 8
    source = array.type
    if pa.types.is_null(target):
        return 0
    if pa.types.is_null(source):
        return _null_bytes(rows, target)
    if isinstance(target, pa.DictionaryType):
        # A dictionary holds at most the values it was made from and one index per row.
        values = array.dictionary if isinstance(array, pa.DictionaryArray) else array
        return validity + rows * int(target.index_type.bit_width) // 8 + _array_bytes(values, target.value_type)
    if isinstance(array, pa.DictionaryArray):
        return validity + _gathered_bytes(array, target)
    if _is_fixed_width(target):
        return validity + (rows * int(target.bit_width) + 7) // 8
    offsets = _OFFSET_BYTES * (rows + 1)
    if _is_view(source) and _is_binary_like(target):
        return validity + offsets + _figure("sum", value_lengths(array))
    if _is_binary_like(target):
        return validity + offsets + (held if _is_binary_like(source) else max(held, rows * _TEXT_BYTES_PER_VALUE))
    if pa.types.is_struct(target) and isinstance(array, pa.StructArray):
        positions = {field.name: index for index, field in enumerate(source)}
        return validity + sum(
            _array_bytes(array.field(positions[field.name]), field.type) if field.name in positions else _null_bytes(rows, field.type) for field in target
        )
    if _is_list_like(target) and _is_list_like(source):
        elements = target.field(0).type
        written = validity + offsets + _elements_bytes(array, elements)
        if isinstance(target, pa.FixedSizeListType) and not pa.types.is_fixed_size_list(source):
            written += _filled_bytes(array.null_count * target.list_size, array.values, elements)
        return written
    # pyarrow casts no other pair of types (26.0.1).
    return held


def _null_bytes(rows: int, target: pa.DataType) -> int:
    """What `rows` nulls take as `target`. pyarrow gives each the full width of its type (26.0.1)."""
    while isinstance(target, pa.BaseExtensionType):
        target = target.storage_type
    if pa.types.is_null(target):
        return 0
    validity = (rows + 7) // 8
    if _is_fixed_width(target):
        return validity + (rows * int(target.bit_width) + 7) // 8
    if pa.types.is_struct(target):
        return validity + sum(_null_bytes(rows, field.type) for field in target)
    if isinstance(target, pa.FixedSizeListType):
        return validity + _null_bytes(rows * target.list_size, target.value_type)
    return validity + _OFFSET_BYTES * (rows + 1)


def _filled_bytes(slots: int, sent: pa.Array, target: pa.DataType) -> int:
    """What the cast writes into the `slots` of the null lists it makes as long as the others.

    It repeats an element that was sent, which matters only where elements differ in size (pyarrow 26.0.1).
    """
    if not len(sent) or _is_fixed_width_throughout(target):
        return _null_bytes(slots, target)
    return slots * _widest(sent, target)


def _elements_bytes(array: pa.Array, value_type: pa.DataType) -> int:
    """The elements of a list or a map as `value_type`, those beneath a null too, since a cast writes them (pyarrow 26.0.1).

    Many rows of a list view may reference one range of elements, so every reference is counted, each at the cost of the
    largest element.
    """
    if pa.types.is_list_view(array.type) or pa.types.is_large_list_view(array.type):
        referenced = _figure("sum", _call("list_value_length", array))
        return referenced * _widest(array.values, value_type) if len(array.values) else 0
    return _array_bytes(array.values, value_type)


def _widest(values: pa.Array, target: pa.DataType) -> int:
    """The most any one of `values` costs as `target`.

    A nested value counts as if it held the widest of each part, since finding the widest whole one would take a Python
    loop as long as the caller's array.
    """
    while isinstance(values, pa.ExtensionArray):
        values = values.storage
    while isinstance(target, pa.BaseExtensionType):
        target = target.storage_type
    if _is_fixed_width(target):
        return (int(target.bit_width) + 7) // 8 + 1
    if not len(values) or pa.types.is_null(target) or pa.types.is_null(values.type):
        return _null_bytes(1, target)
    if isinstance(target, pa.DictionaryType):
        return int(target.index_type.bit_width) // 8 + 1 + _widest(values, target.value_type)
    if isinstance(values, pa.DictionaryArray):
        return _widest(values.dictionary, target)
    source = values.type
    if _is_binary_like(target) and _is_binary_like(source):
        return _figure("max", value_lengths(values)) + _OFFSET_BYTES + 1
    if _is_binary_like(target) and _is_fixed_width(source):
        return max(_TEXT_BYTES_PER_VALUE, int(source.bit_width) // 8) + _OFFSET_BYTES + 1
    if pa.types.is_struct(target) and isinstance(values, pa.StructArray):
        positions = {field.name: index for index, field in enumerate(source)}
        return 1 + sum(_widest(values.field(positions[field.name]), field.type) if field.name in positions else _null_bytes(1, field.type) for field in target)
    if _is_list_like(target) and _is_list_like(source):
        return _OFFSET_BYTES + 1 + _longest(values, target) * _widest(values.values, target.field(0).type)
    return _array_bytes(values, target)


def _longest(lists: pa.Array, target: pa.DataType) -> int:
    """The most elements any one of `lists` has as `target`."""
    if isinstance(target, pa.FixedSizeListType):
        return int(target.list_size)
    if isinstance(lists, pa.MapArray):
        # `list_value_length` takes no map (pyarrow 26.0.1).
        return _figure("max", _call("subtract", lists.offsets.slice(1), lists.offsets.slice(0, len(lists))))
    return _figure("max", _call("list_value_length", lists))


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
        lengths = value_lengths(values).cast(pa.int64()).take(referenced)
        return _OFFSET_BYTES * (rows + 1) + _figure("sum", _call("multiply", lengths, times))
    return rows * _widest(values, target)


def _call(name: str, *arguments: pa.Array) -> pa.Array | pa.Scalar:
    """Call a pyarrow compute function by name, since the type checker cannot see the functions the module generates."""
    return pc.call_function(name, list(arguments))


def _figure(name: str, array: pa.Array) -> int:
    """The number the aggregate `name` gives for `array`, or 0 when there is no value to aggregate."""
    return int(_call(name, array).as_py() or 0)


def _holds_a_view(data_type: pa.DataType) -> bool:
    """Whether a text or binary view lies anywhere in `data_type`."""
    if isinstance(data_type, pa.BaseExtensionType):
        return _holds_a_view(data_type.storage_type)
    if isinstance(data_type, pa.DictionaryType):
        return _holds_a_view(data_type.value_type)
    return _is_view(data_type) or any(_holds_a_view(data_type.field(index).type) for index in range(data_type.num_fields))


def _is_view(data_type: pa.DataType) -> bool:
    return bool(pa.types.is_string_view(data_type) or pa.types.is_binary_view(data_type))


def _is_fixed_width(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_boolean(data_type)
        or pa.types.is_integer(data_type)
        or pa.types.is_floating(data_type)
        or pa.types.is_decimal(data_type)
        or pa.types.is_temporal(data_type)
        or pa.types.is_fixed_size_binary(data_type)
    )


def _is_fixed_width_throughout(data_type: pa.DataType) -> bool:
    """Whether every value of `data_type` takes the same bytes, as a vector or a struct of numbers does."""
    if isinstance(data_type, pa.BaseExtensionType):
        return _is_fixed_width_throughout(data_type.storage_type)
    if pa.types.is_struct(data_type) or pa.types.is_fixed_size_list(data_type):
        return all(_is_fixed_width_throughout(data_type.field(index).type) for index in range(data_type.num_fields))
    return _is_fixed_width(data_type) or bool(pa.types.is_null(data_type))


def _is_binary_like(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_string(data_type)
        or pa.types.is_large_string(data_type)
        or pa.types.is_binary(data_type)
        or pa.types.is_large_binary(data_type)
        or _is_view(data_type)
    )


def _is_list_like(data_type: pa.DataType) -> bool:
    return bool(
        pa.types.is_list(data_type)
        or pa.types.is_large_list(data_type)
        or pa.types.is_fixed_size_list(data_type)
        or pa.types.is_list_view(data_type)
        or pa.types.is_large_list_view(data_type)
        or pa.types.is_map(data_type)
    )
