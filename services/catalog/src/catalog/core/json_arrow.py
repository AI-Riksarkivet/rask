"""Converts between an Arrow schema and the spec's `JsonArrowSchema` (`lance_docs/ns_catalog/spec.yaml`).

The names are those Lance's own backend answers (`rust/lance-namespace/src/schema.rs` at v15.0.0), so a client reads one
form from either. A time is named without its unit and a map is not read back, so a re-type to either is refused. A
dictionary is answered as its value type.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Protocol, cast

import pyarrow as pa
from lance.schema import LanceSchema
from lance_namespace import InternalError, InvalidInputError


class _LanceField(Protocol):
    """A field of a Lance schema, with the `metadata` getter pylance's stub leaves out."""

    @property
    def metadata(self) -> dict[str, str]: ...

    def children(self) -> Sequence[_LanceField]: ...


#: Each type named alone, with the type its name reads back as; `None` where the name says no single type.
_NAMED: Final[tuple[tuple[Callable[[pa.DataType], bool], str, Callable[[], pa.DataType] | None], ...]] = (
    (pa.types.is_null, "null", pa.null),
    (pa.types.is_boolean, "bool", pa.bool_),
    (pa.types.is_int8, "int8", pa.int8),
    (pa.types.is_uint8, "uint8", pa.uint8),
    (pa.types.is_int16, "int16", pa.int16),
    (pa.types.is_uint16, "uint16", pa.uint16),
    (pa.types.is_int32, "int32", pa.int32),
    (pa.types.is_uint32, "uint32", pa.uint32),
    (pa.types.is_int64, "int64", pa.int64),
    (pa.types.is_uint64, "uint64", pa.uint64),
    (pa.types.is_float16, "float16", pa.float16),
    (pa.types.is_float32, "float32", pa.float32),
    (pa.types.is_float64, "float64", pa.float64),
    (pa.types.is_date32, "date32", pa.date32),
    (pa.types.is_date64, "date64", pa.date64),
    (pa.types.is_time32, "time32", None),
    (pa.types.is_time64, "time64", None),
    (lambda data_type: data_type == pa.timestamp("us"), "timestamp", lambda: pa.timestamp("us")),
    (lambda data_type: data_type == pa.duration("us"), "duration", lambda: pa.duration("us")),
    (pa.types.is_string, "utf8", pa.string),
    (pa.types.is_large_string, "large_utf8", pa.large_string),
    (pa.types.is_binary, "binary", pa.binary),
    (pa.types.is_large_binary, "large_binary", pa.large_binary),
)

#: The time units of a timestamp or duration, which Lance and pyarrow spell alike.
_UNITS: Final = frozenset({"s", "ms", "us", "ns"})

#: How Lance spells a timestamp with no zone.
_NO_ZONE: Final = "-"

#: The types answered with their child fields.
_NESTED: Final[tuple[tuple[Callable[[pa.DataType], bool], str], ...]] = (
    (pa.types.is_list, "list"),
    (pa.types.is_large_list, "large_list"),
    (pa.types.is_fixed_size_list, "fixed_size_list"),
    (pa.types.is_struct, "struct"),
    (pa.types.is_map, "map"),
)

#: The lengths each sized type has: a decimal's precision and scale in one number, up to 38 and 76 digits, and the bytes or
#: items of a fixed-size type, an i32. pyarrow raises an untyped error past either, and reads -1 as no fixed size.
_DECIMAL128_LENGTHS: Final = range(1000, 39_000)
_DECIMAL256_LENGTHS: Final = range(1000, 77_000)
_FIXED_SIZES: Final = range(1, 2**31)


def table_schema_json(schema: LanceSchema) -> dict[str, Any]:
    """`schema` as the spec's `JsonArrowSchema`, keyed as on the wire.

    Raises:
        InternalError: A column's type has no JSON form.
    """
    arrow = schema.to_pyarrow()
    stored = cast("Sequence[_LanceField]", schema.fields())  # pylance's stub leaves `metadata` out
    answered: dict[str, Any] = {"fields": [_field_json(arrow.field(index), field) for index, field in enumerate(stored)]}
    if arrow.metadata:
        answered["metadata"] = _text(arrow.metadata)
    return answered


def _field_json(field: pa.Field, stored: _LanceField | None) -> dict[str, Any]:
    """`field` as JSON, with the metadata of the Lance field it came from: pyarrow drops an extension type's.

    `stored` is `None` for a fixed-size list's item, for which Lance has no field.
    """
    data_type = field.type.storage_type if isinstance(field.type, pa.BaseExtensionType) else field.type
    answered: dict[str, Any] = {"name": field.name, "nullable": field.nullable, "type": _type_json(data_type, stored.children() if stored is not None else ())}
    metadata = stored.metadata if stored is not None else _text(field.metadata or {})
    if metadata:
        answered["metadata"] = dict(metadata)
    return answered


def _type_json(data_type: pa.DataType, children: Sequence[_LanceField]) -> dict[str, Any]:
    if pa.types.is_dictionary(data_type):
        return _type_json(data_type.value_type, children)
    for matches, name, _ in _NAMED:
        if matches(data_type):
            return {"type": name}
    if isinstance(data_type, pa.TimestampType):
        return {"type": f"timestamp:{data_type.unit}:{data_type.tz or _NO_ZONE}"}
    if isinstance(data_type, pa.DurationType):
        return {"type": f"duration:{data_type.unit}"}
    if pa.types.is_decimal128(data_type) or pa.types.is_decimal256(data_type):
        # The backend encodes precision and scale in one number.
        return {"type": f"decimal{data_type.bit_width}", "length": data_type.precision * 1000 + data_type.scale}
    if pa.types.is_fixed_size_binary(data_type):
        return {"type": "fixed_size_binary", "length": data_type.byte_width}
    if pa.types.is_map(data_type) and data_type.keys_sorted:
        raise InternalError(f"a map with sorted keys has no JSON form: {data_type}")
    for matches, name in _NESTED:
        if matches(data_type):
            fields = [_field_json(data_type.field(index), children[index] if index < len(children) else None) for index in range(data_type.num_fields)]
            answered: dict[str, Any] = {"type": name, "fields": fields}
            if pa.types.is_fixed_size_list(data_type):
                answered["length"] = data_type.list_size
            return answered
    raise InternalError(f"the column type {data_type} has no JSON form")


def arrow_type(data_type: Mapping[str, Any]) -> pa.DataType:
    """The Arrow type a `JsonArrowDataType` names.

    Names are read case-insensitively and `boolean` as `bool`, as Lance's own parser reads them.

    Raises:
        InvalidInputError: The name is unknown or names no single type, the length is none its type has, or a nested type's
            fields do not fit it.
    """
    spelled = data_type.get("type")
    if isinstance(spelled, str) and ":" in spelled:
        return _temporal_type(spelled)
    name = spelled.lower() if isinstance(spelled, str) else None
    name = "bool" if name == "boolean" else name
    # Zero is no sized type's length, so a missing one is refused as a wrong one is.
    length = given if isinstance(given := data_type.get("length"), int) else 0
    fields = [_arrow_field(field) for field in data_type.get("fields") or []]
    for _, named, build in _NAMED:
        if name == named and build is not None:
            return build()
    if name == "decimal128" and length in _DECIMAL128_LENGTHS:
        return pa.decimal128(*divmod(length, 1000))
    if name == "decimal256" and length in _DECIMAL256_LENGTHS:
        return pa.decimal256(*divmod(length, 1000))
    if name == "fixed_size_binary" and length in _FIXED_SIZES:
        return pa.binary(length)
    if name in ("list", "large_list") and len(fields) == 1:
        return pa.list_(fields[0]) if name == "list" else pa.large_list(fields[0])
    if name == "fixed_size_list" and len(fields) == 1 and length in _FIXED_SIZES:
        return pa.list_(fields[0], length)
    if name == "struct" and fields:
        return pa.struct(fields)
    raise InvalidInputError(f"no column type is spelled {dict(data_type)!r}")


def _temporal_type(spelled: str) -> pa.DataType:
    """The type `timestamp:<unit>:<zone>` or `duration:<unit>` names. The zone is read as written, the rest in any case.

    Raises:
        InvalidInputError: `spelled` has neither form.
    """
    parts = spelled.split(":", 2)
    kind, unit = parts[0].lower(), parts[1].lower()
    if unit in _UNITS and kind == "duration" and len(parts) == 2:
        return pa.duration(unit)
    if unit in _UNITS and kind == "timestamp" and len(parts) == 3 and parts[2]:
        return pa.timestamp(unit, tz=None if parts[2] == _NO_ZONE else parts[2])
    raise InvalidInputError(f"no column type is spelled {spelled!r}")


def _arrow_field(field: Mapping[str, Any]) -> pa.Field:
    if not isinstance(field, Mapping) or not isinstance(field.get("name"), str) or not isinstance(field.get("type"), Mapping):
        raise InvalidInputError(f"a nested type's field is spelled {field!r}, not as a JsonArrowField")
    return pa.field(field["name"], arrow_type(field["type"]), nullable=field.get("nullable", True) is not False)


def _text(metadata: Mapping[bytes, bytes]) -> dict[str, str]:
    return {key.decode(): value.decode() for key, value in metadata.items()}
