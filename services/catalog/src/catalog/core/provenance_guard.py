"""What a table's writer may not change: the platform's own schema metadata, and the table's primary key.

Schema metadata under `lineage.*` and `rask.*` is the platform's claim about the table, so every door refuses a write to
it. The primary key is refused here because Lance does not refuse it: on pylance 12, dropping the key column, re-typing
it (even to the same type) or dropping a struct that holds it is accepted and leaves a table with no key. Lance itself
refuses a nullable key and a change to the key's field metadata.
"""

from collections.abc import Iterable, Mapping, Sequence
from typing import Final

import pyarrow as pa
from lance_namespace import InvalidInputError

from catalog.core import primary_keys
from lakehouse.naming import PLATFORM_PREFIX


#: The schema-metadata prefixes only the platform writes.
RESERVED_METADATA_PREFIXES: Final = ("lineage.", PLATFORM_PREFIX)


def metadata_text(key: str | bytes) -> str:
    """A metadata key or value as text: Arrow keeps them in bytes, a caller's map in str."""
    return key.decode() if isinstance(key, bytes) else key


def is_reserved_key(key: str | bytes) -> bool:
    """Whether a schema-metadata key is the platform's."""
    return metadata_text(key).startswith(RESERVED_METADATA_PREFIXES)


def refuse_reserved_keys(keys: Iterable[str | bytes], *, door: str) -> None:
    """Refuse a write that sets or deletes a reserved key.

    Raises:
        InvalidInputError: One or more of `keys` is reserved.
    """
    reserved = sorted({metadata_text(key) for key in keys if is_reserved_key(key)})
    if reserved:
        raise InvalidInputError(
            f"{door}: schema metadata under {', '.join(p + '*' for p in RESERVED_METADATA_PREFIXES)} is written by the platform only; "
            f"refusing to set or delete {', '.join(reserved)}"
        )


def field_labels(schema: pa.Schema) -> dict[str, dict[str, str]]:
    """The `rask.*` metadata of each field that has any, by the field's dotted path."""
    found: dict[str, dict[str, str]] = {}

    def walk(field: pa.Field, prefix: str) -> None:
        path = f"{prefix}{field.name}"
        if governed := {
            metadata_text(key): metadata_text(value) for key, value in (field.metadata or {}).items() if metadata_text(key).startswith(PLATFORM_PREFIX)
        }:
            found[path] = governed
        if pa.types.is_struct(field.type):
            for index in range(field.type.num_fields):
                walk(field.type.field(index), f"{path}.")

    for field in schema:
        walk(field, "")
    return found


def protected_paths(schema: pa.Schema) -> dict[str, str]:
    """The column paths a writer may not drop, rename or re-type, each with the reason: the key and its ancestors."""
    protected: dict[str, str] = {}
    for key in primary_keys.declared_key(schema):
        protected[key] = "the table's primary key"
        parts = key.split(".")
        for depth in range(1, len(parts)):
            protected.setdefault(".".join(parts[:depth]), f"an ancestor of primary key {key!r}")
    return protected


def _refuse(door: str, verb: str, hits: Mapping[str, str]) -> None:
    named = "; ".join(f"{path!r} is {why}" for path, why in sorted(hits.items()))
    raise InvalidInputError(f"{door}: refusing to {verb} {named} — the primary key is not writer-alterable")


def refuse_provenance_drop(schema: pa.Schema, columns: Sequence[str]) -> None:
    """Refuse to drop `columns` when that would remove any part of the primary key.

    Raises:
        InvalidInputError: A named column is protected or holds a protected path.
    """
    protected = protected_paths(schema)
    hits = {path: why for path, why in protected.items() for column in columns if path == column or path.startswith(f"{column}.")}
    if hits:
        _refuse("drop_columns", "drop", hits)


def refuse_provenance_alter(schema: pa.Schema, alterations: Sequence[Mapping[str, object]]) -> None:
    """Refuse `alterations`, in pylance's shape, that rename or re-type any part of the primary key.

    A change of nullability passes: Lance refuses it itself.

    Raises:
        InvalidInputError: An alteration renames or re-types a protected path.
    """
    protected = protected_paths(schema)
    hits = {
        str(alteration["path"]): protected[str(alteration["path"])]
        for alteration in alterations
        if str(alteration.get("path")) in protected and ("name" in alteration or "data_type" in alteration)
    }
    if hits:
        _refuse("alter_columns", "rename or re-type", hits)


def _bare(data_type: pa.DataType) -> pa.DataType:
    """`data_type` without its struct children's metadata and nullability, so two shapes compare by type alone."""
    if pa.types.is_struct(data_type):
        return pa.struct([pa.field(data_type.field(i).name, _bare(data_type.field(i).type)) for i in range(data_type.num_fields)])
    return data_type


def keep_provenance(table_schema: pa.Schema, payload: pa.Table) -> pa.Table:
    """The rows a create with `mode=Overwrite` writes over an existing table, carrying the table's key and reserved metadata.

    The overwrite is a new version of the same table, and Lance takes its schema from the payload, so without this the
    payload would erase both. The payload may add, drop or re-type any other column and set any other metadata.

    Raises:
        InvalidInputError: The payload lacks a protected column, or gives it another type.
    """
    protected = {path: why for path, why in protected_paths(table_schema).items() if "." not in path}
    names = set(payload.schema.names)
    hits = {
        path: why
        for path, why in protected.items()
        if path not in names or not _bare(payload.schema.field(path).type).equals(_bare(table_schema.field(path).type))
    }
    if hits:
        _refuse("create?mode=overwrite", "drop or re-type", hits)
    fields = [table_schema.field(field.name) if field.name in protected else field for field in payload.schema]
    columns = [payload.column(field.name).cast(field.type) if field.name in protected else payload.column(field.name) for field in fields]
    metadata = {key: value for key, value in (payload.schema.metadata or {}).items() if not is_reserved_key(key)}
    metadata |= {key: value for key, value in (table_schema.metadata or {}).items() if is_reserved_key(key)}
    return pa.Table.from_arrays(columns, schema=pa.schema(fields, metadata=metadata or None))
