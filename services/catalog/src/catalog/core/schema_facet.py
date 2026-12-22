"""Renders an Arrow schema as the fields of an OpenLineage `SchemaDatasetFacet`, with short names for the column types."""

import pyarrow as pa

from catalog.core.blobs import is_blob_field


#: The extension names of a JSON column: `pa.json_()` reads back as the first, Lance documents the second.
_JSON_EXTENSION_NAMES = frozenset({"arrow.json", "lance.json"})

#: One `{"name", "type"}` dict a column, as they go on the wire.
type SchemaFields = list[dict[str, str]]


def type_label(field: pa.Field) -> str:
    """The column's type for lineage: `blob`, `json`, `binary` or `array<item>`, else pyarrow's own spelling."""
    if is_blob_field(field):
        return "blob"
    dtype = field.type
    if getattr(dtype, "extension_name", None) in _JSON_EXTENSION_NAMES:
        return "json"
    if pa.types.is_fixed_size_list(dtype) or pa.types.is_list(dtype) or pa.types.is_large_list(dtype):
        return f"array<{dtype.value_type}>"
    if pa.types.is_binary(dtype) or pa.types.is_large_binary(dtype):
        return "binary"
    return str(dtype)


def facet_fields(schema: pa.Schema) -> SchemaFields:
    """The facet's `fields` for `schema`, one a top-level column."""
    return [{"name": field.name, "type": type_label(field)} for field in schema]
