"""The `lance-encoding:*` knobs of a table: judged before a commit, and stamped on the fields each one acts on.

Lance reads these knobs from field metadata on every later write and does not check them at commit. A bad compression
scheme makes every later append fail, a bad `dict-size-ratio` panics, and other bad values are ignored (pylance 13). So a
value Lance cannot honour is refused 400 before anything is written. The knobs and the types they act on follow
`lance_docs/lance/format/file/encoding.md`, and measurement where pylance 13 acts on more types than it lists.
"""

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Final

import pyarrow as pa
from lance_namespace import InvalidInputError
from pydantic import BaseModel, ConfigDict

from catalog.core import blobs


if TYPE_CHECKING:
    import lance
    from lance.lance.schema import LanceField


PREFIX = "lance-encoding:"
#: Refused whatever its value: it overrides the layout Lance chooses for each page, on every later write.
_STRUCTURAL = PREFIX + "structural-encoding"
#: The levels zstd takes; no other scheme takes one.
_ZSTD_LEVELS = range(23)
#: The numbers Rust's `str::parse` reads. Python's `int` and `float` accept more, such as `1_0` and `inf`. An integer holds
#: the digits of an i64 at most, since Python's `int` raises past 4,300 digits.
_INTEGER = re.compile(r"[+-]?[0-9]{1,19}")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
PACKED = PREFIX + "packed"
_EXTENSION_NAME = "ARROW:extension:name"
#: The `packed` values file versions 2.1 and later read as true, in any case. Lance ignores every other value.
_PACKING = frozenset({"true", "1", "yes", "on"})
_PACKED_VALUES = _PACKING | {"false", "0", "no", "off"}
#: A blob column's placement thresholds, each a non-negative integer that fits 64 bits. Lance answers a bad one on write
#: with an `OSError`, which would be a 500.
_BLOB_THRESHOLDS = frozenset({PREFIX + "blob-inline-size-threshold", PREFIX + "blob-dedicated-size-threshold"})
_UNSIGNED = re.compile(r"[0-9]{1,20}")
_USIZE_MAX = 2**64 - 1
_I64_MAX = 2**63 - 1


class Knob(BaseModel):
    """One `lance-encoding:*` knob."""

    model_config = ConfigDict(frozen=True)

    accepts: Callable[[str], bool]
    #: The accepted values in words, for a refusal.
    expected: str
    #: Whether the knob has an effect on a field of this type.
    acts_on: Callable[[pa.DataType], bool]
    #: For a compression level, the scheme knob that must be zstd beside it.
    level_of: str | None = None


def _is_leaf(dtype: pa.DataType) -> bool:
    return not pa.types.is_nested(dtype)


def _is_dictionary_leaf(dtype: pa.DataType) -> bool:
    return _is_leaf(dtype) and not pa.types.is_boolean(dtype)


def _is_split_leaf(dtype: pa.DataType) -> bool:
    return any(is_numeric(dtype) for is_numeric in (pa.types.is_integer, pa.types.is_floating, pa.types.is_temporal)) and dtype.bit_width in (32, 64)


def _is_varying_leaf(dtype: pa.DataType) -> bool:
    """Whether the values of `dtype` vary in length: text and bytes.

    `encoding.md` lists fixed-width values for the chunk size too, but pylance 15.0.0 writes those the same with any size.
    """
    predicates = (pa.types.is_string, pa.types.is_large_string, pa.types.is_string_view)
    return any(is_varying(dtype) for is_varying in (*predicates, pa.types.is_binary, pa.types.is_large_binary, pa.types.is_binary_view))


def _choice(values: Iterable[str], acts_on: Callable[[pa.DataType], bool]) -> Knob:
    allowed = frozenset(values)
    return Knob(accepts=allowed.__contains__, expected=f"one of {sorted(allowed)}", acts_on=acts_on)


def _is_integer(value: str) -> bool:
    return _INTEGER.fullmatch(value) is not None


def _is_divisor(value: str) -> bool:
    return _is_integer(value) and int(value) > 1


def _is_chunk_size(value: str) -> bool:
    # Lance reads 0 and a negative number as the smallest chunk, and skips a value past an i64 (pylance 15.0.0).
    return _is_integer(value) and 1 <= int(value) <= _I64_MAX


def _decimal(value: str) -> float | None:
    return float(value) if _DECIMAL.fullmatch(value) else None


def _is_ratio_from_zero(value: str) -> bool:
    ratio = _decimal(value)
    return ratio is not None and 0.0 <= ratio <= 1.0


def _is_ratio_above_zero(value: str) -> bool:
    ratio = _decimal(value)
    return ratio is not None and 0.0 < ratio <= 1.0


#: Every knob a create may set. The schemes are the ones Lance's encoder knows, spelled in lower case only.
_KNOBS: Final[frozendict[str, Knob]] = frozendict(
    {
        "compression": _choice(("none", "fsst", "lz4", "zstd"), _is_leaf),
        "compression-level": Knob(accepts=_is_integer, expected="an integer of at most 19 digits", acts_on=_is_leaf, level_of="compression"),
        "general": _choice(("off", "on"), _is_leaf),
        "rle-threshold": Knob(accepts=_is_ratio_from_zero, expected="a decimal from 0 to 1", acts_on=_is_dictionary_leaf),
        "dict-divisor": Knob(accepts=_is_divisor, expected="an integer greater than 1", acts_on=_is_dictionary_leaf),
        "dict-size-ratio": Knob(accepts=_is_ratio_above_zero, expected="a decimal above 0 and at most 1", acts_on=_is_dictionary_leaf),
        "dict-values-compression": _choice(("none", "lz4", "zstd"), _is_dictionary_leaf),
        "dict-values-compression-level": Knob(
            accepts=_is_integer, expected="an integer of at most 19 digits", acts_on=_is_dictionary_leaf, level_of="dict-values-compression"
        ),
        "bss": _choice(("off", "on", "auto"), _is_split_leaf),
        "minichunk-size": Knob(accepts=_is_chunk_size, expected=f"a number of bytes from 1 to {_I64_MAX}", acts_on=_is_varying_leaf),
        "packed": Knob(
            accepts=lambda value: value.lower() in _PACKED_VALUES, expected=f"one of {sorted(_PACKED_VALUES)} in any case", acts_on=pa.types.is_struct
        ),
    }
)


def packs(field: pa.Field) -> bool:
    """Whether a 2.1 or 2.2 file holds the struct `field` as one packed column."""
    return (field.metadata or {}).get(PACKED.encode(), b"").decode(errors="replace").lower() in _PACKING


def packs_at_2_0(field: pa.Field) -> bool:
    """Whether a 2.0 file holds the struct `field` as one packed column: any `packed` value does it, `false` included."""
    return PACKED.encode() in (field.metadata or {})


def _judge(key: str, value: str, encoding: Mapping[str, str]) -> None:
    """Refuse a knob whose value Lance cannot honour; `encoding` holds the knobs set beside it.

    Raises:
        InvalidInputError: The key or its value is not accepted.
    """
    if key == _STRUCTURAL:
        raise InvalidInputError(f"{key} is not accepted: a forced layout overrides Lance's own choice on every later write to the table")
    if key in _BLOB_THRESHOLDS:
        if _UNSIGNED.fullmatch(value) is None or int(value) > _USIZE_MAX:
            raise InvalidInputError(f"{key}={value!r} is not accepted: Lance takes a non-negative integer")
        return
    knob = _KNOBS[key.removeprefix(PREFIX)]
    if not knob.accepts(value):
        raise InvalidInputError(f"{key}={value!r} is not accepted: Lance takes {knob.expected}")
    if knob.level_of is not None:
        scheme = PREFIX + knob.level_of
        if encoding.get(scheme) != "zstd":
            raise InvalidInputError(f"{key} is accepted only beside {scheme}=zstd: no other scheme takes a level")
        if int(value) not in _ZSTD_LEVELS:
            raise InvalidInputError(f"{key}={value!r} is not accepted: zstd takes a level from 0 to 22")


def _is_judged(key: str) -> bool:
    return key == _STRUCTURAL or key in _BLOB_THRESHOLDS or (key.startswith(PREFIX) and key.removeprefix(PREFIX) in _KNOBS)


def require_valid_encoding(properties: Mapping[str, str] | None) -> dict[str, str]:
    """The `lance-encoding:*` knobs among a create's `properties`.

    Raises:
        InvalidInputError: A knob is unknown or has a value Lance cannot honour. Unknown knobs are refused because Lance
            reads a misspelt one as absent. A blob threshold is refused here too: it belongs on its own field.
    """
    if properties is None:
        return {}
    encoding = {key: value for key, value in properties.items() if key.startswith(PREFIX)}
    for key, value in encoding.items():
        if key != _STRUCTURAL and key.removeprefix(PREFIX) not in _KNOBS:
            raise InvalidInputError(f"{key} is not an encoding knob Lance defines; the knobs are {sorted(PREFIX + name for name in _KNOBS)}")
        _judge(key, value, encoding)
    return encoding


def _judged_keys(field: pa.Field) -> dict[str, str]:
    decoded = {key.decode(errors="replace"): value.decode(errors="replace") for key, value in (field.metadata or {}).items()}
    return {key: value for key, value in decoded.items() if _is_judged(key)}


def _fields_within(fields: Iterable[pa.Field]) -> Iterator[pa.Field]:
    for field in fields:
        yield field
        yield from _fields_within(field.type.field(i) for i in range(field.type.num_fields))


def require_valid_field_encoding(schema: pa.Schema) -> None:
    """Refuse a payload field, at any depth, holding a knob or blob threshold Lance cannot honour.

    Any other `lance-encoding:` key on a field is left to Lance, the blob-v1 marker `lance-encoding:blob` among them.

    Raises:
        InvalidInputError: A field holds such a value.
    """
    for field in _fields_within(schema):
        encoding = _judged_keys(field)
        for key, value in encoding.items():
            _judge(key, value, encoding)


def _encoding_by_field_id(dataset: lance.LanceDataset) -> dict[int, dict[str, str]]:
    """The judged keys of each field by its Lance field id, which a rename keeps and a re-type replaces."""
    found: dict[int, dict[str, str]] = {}

    def visit(field: LanceField, declared: pa.Field | None) -> None:
        found[field.id()] = _judged_keys(declared) if declared is not None else {}
        dtype = declared.type if declared is not None else None
        # A blob-v2 column is an Arrow extension type with no children of its own, over the struct Lance lists.
        storage = dtype.storage_type if isinstance(dtype, pa.ExtensionType) else dtype
        named = {storage.field(i).name: storage.field(i) for i in range(storage.num_fields)} if storage is not None else {}
        for child in field.children():
            visit(child, named.get(child.name()))

    for field in dataset.lance_schema.fields():
        visit(field, dataset.schema.field(field.name()))
    return found


#: The metadata keys by which Lance reads what a file holds, not only by which it writes the next one. After a change of
#: one the rows already written read as null, or fail to read (pylance 15.0.0, files at 2.0, 2.1 and 2.2). No other knob
#: here changes a read.
_LAYOUT_KEYS = frozenset({PACKED, blobs.LEGACY_MARK, _EXTENSION_NAME})
#: The extension types Lance stores in a form of its own. Any other name is a label to it.
_STORED_EXTENSIONS = frozenset({blobs.BLOB_V2_EXTENSION_NAME, "lance.json", "arrow.json"})


def _layout_by_field_id(dataset: lance.LanceDataset) -> dict[int, tuple[str, dict[str, str]]]:
    """The path of each field and the metadata Lance reads its values by, by the field's id."""
    found: dict[int, tuple[str, dict[str, str]]] = {}

    def visit(field: LanceField, parent: str) -> None:
        path = f"{parent}{field.name()}"
        # pylance's stub does not declare `LanceField.metadata`.
        held = getattr(field, "metadata", None)
        if not isinstance(held, dict):
            raise TypeError(f"pylance answered the metadata of field {path!r} as {type(held).__name__}, not a dict")
        layout = {str(key): str(value) for key, value in held.items() if key in _LAYOUT_KEYS}
        if layout.get(_EXTENSION_NAME) not in _STORED_EXTENSIONS:
            layout.pop(_EXTENSION_NAME, None)
        found[field.id()] = (path, layout)
        for child in field.children():
            visit(child, f"{path}.")

    for field in dataset.lance_schema.fields():
        visit(field, "")
    return found


def _data_files(dataset: lance.LanceDataset) -> set[str]:
    return {file.path for fragment in dataset.get_fragments() for file in fragment.data_files()}


def _refuse_a_layout_the_files_do_not_have(before: lance.LanceDataset, after: lance.LanceDataset) -> None:
    """Refuse a key that is added or given another value.

    Taking one away repairs a table whose files never had that layout, and where they do have it Lance refuses that itself
    (pylance 15.0.0, files at 2.1 and later).
    """
    held = _layout_by_field_id(before)
    changed = {path: layout.items() - held[id_][1].items() for id_, (path, layout) in _layout_by_field_id(after).items() if id_ in held}
    changed = {path: keys for path, keys in changed.items() if keys}
    # A commit that replaces every file has written the rows anew.
    if changed and not _data_files(before).isdisjoint(_data_files(after)):
        path, keys = next(iter(changed.items()))
        raise InvalidInputError(
            f"{min(key for key, _ in keys)} cannot change on column {path!r} once the table holds rows: Lance would no longer read the rows "
            "already written; create a table with it and copy the rows there"
        )


def require_no_new_invalid_encoding(before: lance.LanceDataset | None, after: lance.LanceDataset) -> None:
    """Refuse the uncommitted version `after` when it adds or changes a knob to a value Lance cannot honour.

    A knob a field already held in `before` is not judged again, so a table with a bad one still takes other commits.

    Raises:
        InvalidInputError: A knob or blob threshold the commit adds or changes is not accepted, or the commit changes how
            Lance reads a field whose rows it keeps.
    """
    if before is not None:
        _refuse_a_layout_the_files_do_not_have(before, after)
    held = _encoding_by_field_id(before) if before is not None else {}
    for field_id, encoding in _encoding_by_field_id(after).items():
        was = held.get(field_id, {})
        for key, value in encoding.items():
            if was.get(key) != value:
                _judge(key, value, encoding)


def _stamped(field: pa.Field, encoding: Mapping[str, str]) -> pa.Field:
    # Lance reads a knob from the leaf's own metadata, never its parent's, and none within a fixed-size list. Maps are left
    # alone: what Lance does with a knob there is unknown.
    dtype = field.type
    if pa.types.is_struct(dtype):
        dtype = pa.struct([_stamped(child, encoding) for child in dtype])
    elif pa.types.is_list(dtype):
        dtype = pa.list_(_stamped(dtype.value_field, encoding))
    elif pa.types.is_large_list(dtype):
        dtype = pa.large_list(_stamped(dtype.value_field, encoding))
    knobs = {key: value for key, value in encoding.items() if _KNOBS[key.removeprefix(PREFIX)].acts_on(dtype)}
    stamped = field.with_type(dtype)
    return stamped.with_metadata({**(field.metadata or {}), **knobs}) if knobs else stamped


def stamp_encoding(table: pa.Table, properties: Mapping[str, str] | None) -> pa.Table:
    """`table` with each `lance-encoding:*` property stamped on the fields it acts on.

    Raises:
        InvalidInputError: A property is not accepted (`require_valid_encoding`).
    """
    encoding = require_valid_encoding(properties)
    if not encoding:
        return table
    schema = pa.schema([_stamped(field, encoding) for field in table.schema], metadata=table.schema.metadata)
    return pa.Table.from_arrays(table.columns, schema=schema)
