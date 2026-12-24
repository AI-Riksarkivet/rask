"""Finds Lance blob-v2 columns in an Arrow schema, and their descriptors in scanned values, without reading a payload."""

import logging
from collections.abc import Iterator
from typing import cast

import pyarrow as pa


__all__ = [
    "BLOB_V2_EXTENSION_NAME",
    "EXTERNAL_KIND",
    "LEGACY_MARK",
    "blob_descriptors",
    "holds_blob",
    "is_blob_field",
    "nested_fields",
    "schema_has_blob",
]


log = logging.getLogger(__name__)

#: The Arrow extension name Lance stamps on a blob-v2 column (`lance_docs/lance/guide/blob.md`).
BLOB_V2_EXTENSION_NAME = "lance.blob.v2"
#: The metadata key that marks a plain binary column as blobs (`lance_docs/lance/guide/data_types.md`).
LEGACY_MARK = "lance-encoding:blob"


def is_blob_field(field: pa.Field) -> bool:
    """Whether `field` is a blob-v2 column.

    The type is registered when `lance` is imported; before that the name is only in the field's metadata.
    """
    if getattr(field.type, "extension_name", None) == BLOB_V2_EXTENSION_NAME:
        return True
    metadata = field.metadata or {}
    return bool(metadata.get(b"ARROW:extension:name") == BLOB_V2_EXTENSION_NAME.encode())


def nested_fields(field: pa.Field) -> list[pa.Field]:
    """The fields directly beneath `field` that may hold a blob: a struct's children, a list's or large list's item.

    Lance allows a blob beneath no other container (`lance_docs/lance/format/table/blob.md` § Table Schema).
    """
    dtype = field.type
    if pa.types.is_struct(dtype):
        return [dtype.field(i) for i in range(dtype.num_fields)]
    if pa.types.is_list(dtype) or pa.types.is_large_list(dtype):
        return [dtype.value_field]
    return []


def holds_blob(field: pa.Field) -> bool:
    """Whether `field` is a blob-v2 field or holds one at any depth."""
    return is_blob_field(field) or any(holds_blob(child) for child in nested_fields(field))


def blob_descriptors(value: object, field: pa.Field) -> Iterator[tuple[str, tuple[str, ...], dict[str, object]]]:
    """The non-null blob descriptors in `value`, one value of `field` from a descriptor scan's `to_pylist`.

    Yields:
        The descriptor's place in the value (`page.img`, `pages[0]`), the schema's field names from the column down
        (`("pages", "item")`), and the descriptor.
    """
    yield from _descriptors(value, field, field.name, names=(field.name,))


def _descriptors(value: object, field: pa.Field, path: str, *, names: tuple[str, ...]) -> Iterator[tuple[str, tuple[str, ...], dict[str, object]]]:
    # The schema says what is a descriptor, since a user's struct may hold a `kind` too. The casts follow it: pyarrow is untyped.
    if value is None:
        return
    if is_blob_field(field):
        descriptor = cast(dict[str, object], value)
        # A null blob is a null descriptor, or in some released schemas one whose `kind` is null
        # (`lance_docs/lance/format/table/blob.md` § Null Descriptors).
        if descriptor.get("kind") is not None:
            yield path, names, descriptor
        return
    if pa.types.is_struct(field.type):
        struct = cast(dict[str, object], value)
        for child in nested_fields(field):
            if holds_blob(child):
                yield from _descriptors(struct.get(child.name), child, f"{path}.{child.name}", names=(*names, child.name))
        return
    (item,) = nested_fields(field) or (None,)
    if item is not None:
        for position, element in enumerate(cast(list[object], value)):
            yield from _descriptors(element, item, f"{path}[{position}]", names=(*names, item.name))


def schema_has_blob(schema: pa.Schema) -> bool:
    """Whether any field in `schema` is or holds a blob-v2 field."""
    return any(holds_blob(field) for field in schema)


#: The descriptor `kind` of an external blob, whose bytes lie at a URI the dataset does not own
#: (`lance_docs/lance/format/table/blob.md`).
EXTERNAL_KIND = 3
