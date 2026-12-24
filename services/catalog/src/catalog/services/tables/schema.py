"""A table's columns and metadata: add, alter and drop columns, and its schema-level and field metadata."""

from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any, cast

import lance
import pyarrow as pa
from lance.dataset import AlterColumn  # noqa: TID251 — a type lance exports only from its dataset module, not an open
from lance_namespace import (
    AlterTableAddColumnsRequest,
    AlterTableAddColumnsResponse,
    AlterTableAlterColumnsRequest,
    AlterTableAlterColumnsResponse,
    AlterTableDropColumnsRequest,
    AlterTableDropColumnsResponse,
    InvalidInputError,
    UnsupportedOperationError,
    UpdateFieldMetadataResponse,
)

from catalog.core import json_arrow, provenance_guard
from catalog.core.expression_bounds import Built
from catalog.core.expression_reads import rows_a_batch_building
from catalog.core.lance_refusals import column_op
from catalog.core.version_retention import recorded_branch
from catalog.services import table_claims
from catalog.services.tables.commits import captured, commit_stamped, commit_stamped_keeping_labels
from lakehouse.storage.options import StorageOptions


__all__ = [
    "add_columns",
    "alter_columns",
    "drop_columns",
    "filter_internal_metadata",
    "update_field_metadata",
    "update_schema_metadata",
    "user_schema_metadata",
]


def add_columns(
    table: table_claims.DoorTable, so: StorageOptions, req: AlterTableAddColumnsRequest, *, built: Sequence[Built], transaction_properties: dict[str, str]
) -> AlterTableAddColumnsResponse:
    """Add columns whose values are computed once from SQL expressions, in one commit.

    `built` is what `refuse_unbounded_expressions` answered for the expressions.

    Raises:
        UnsupportedOperationError: An entry declares a `virtual_column` or a `computed` column, even beside an expression.
        InvalidInputError: There is no entry, an entry has no expression, two entries name one column, or the expressions
            build more for a row than one request may hold.
    """
    columns = req.new_columns or []
    if any(column.virtual_column is not None for column in columns):
        raise UnsupportedOperationError("virtual_column add_columns is not supported by this backend")
    if any(column.computed is not None for column in columns):
        raise UnsupportedOperationError(
            "computed add_columns is not supported by this backend — the expression binding and its backfill are both unimplemented for the dir backend"
        )
    if not columns or any(not column.expression for column in columns):
        raise InvalidInputError("add_columns requires a SQL expression for each new column")
    named = Counter(column.name for column in columns)
    if twice := sorted(name for name, count in named.items() if count > 1):
        raise InvalidInputError(f"add_columns names each new column once, but names {twice} more than once")
    transforms = {column.name: column.expression for column in columns if column.expression}
    dataset = table.open(so, branch=req.branch)
    batch_rows = rows_a_batch_building(dataset, "new_columns", built)
    with column_op("add_columns", dataset.schema.names):
        version, _ = commit_stamped(
            table,
            so,
            transaction_properties,
            plan=captured(table, so, lambda handle: _add(handle, transforms, batch_rows=batch_rows), branch=req.branch),
            branch=req.branch,
            opened=dataset,
        )
    return AlterTableAddColumnsResponse(version=version)


def _add(handle: lance.LanceDataset, transforms: dict[str, str], *, batch_rows: int) -> None:
    try:
        handle.add_columns(transforms, batch_size=batch_rows)
    except RuntimeError:
        # Lance ends its own task on a field read inside a list, such as `l['x']`, and gives no reason. It names the reason
        # when the field is part of a larger expression (pylance 15.0.0).
        _ = handle.scanner(columns={name: f"({sql}) IS NULL" for name, sql in transforms.items()}, limit=1).projected_schema
        raise


def alter_columns(
    table: table_claims.DoorTable, so: StorageOptions, req: AlterTableAlterColumnsRequest, *, transaction_properties: dict[str, str]
) -> AlterTableAlterColumnsResponse:
    """Rename columns, change their type or change whether they may be null, in one commit.

    Raises:
        UnsupportedOperationError: An entry alters a `virtual_column`.
        InvalidInputError: An entry names a column and no change to it.
    """
    if any(entry.virtual_column is not None for entry in req.alterations or []):
        raise UnsupportedOperationError("virtual_column alter_columns is not supported by this backend")
    alterations: list[dict[str, object]] = []
    for entry in req.alterations or []:
        alteration: dict[str, object] = {"path": entry.path}
        if entry.rename is not None:
            alteration["name"] = entry.rename
        if entry.nullable is not None:
            alteration["nullable"] = entry.nullable
        dt = getattr(entry, "data_type", None)
        if dt is not None:
            alteration["data_type"] = json_arrow.arrow_type(dt if isinstance(dt, dict) else dt.model_dump())
        if len(alteration) == 1:
            raise InvalidInputError(f"alter_columns names {entry.path!r} and no change to it: give `rename`, `nullable` or `data_type`")
        alterations.append(alteration)
    dataset = table.open(so, branch=req.branch)
    schema = dataset.schema
    provenance_guard.refuse_provenance_alter(schema, alterations)

    def alter(handle: lance.LanceDataset) -> None:
        # pylance 15.0.0's stub types each argument as `Iterable[AlterColumn]`, but it takes one `AlterColumn`. A release
        # with https://github.com/lance-format/lance/pull/12094 needs no cast.
        handle.alter_columns(*(cast("Iterable[AlterColumn]", alteration) for alteration in alterations))

    with column_op("alter_columns", schema.names):
        version, _ = commit_stamped_keeping_labels(
            table, so, transaction_properties, plan=captured(table, so, alter, branch=req.branch), branch=req.branch, opened=dataset
        )
    return AlterTableAlterColumnsResponse(version=version)


def drop_columns(
    table: table_claims.DoorTable, so: StorageOptions, req: AlterTableDropColumnsRequest, *, transaction_properties: dict[str, str]
) -> AlterTableDropColumnsResponse:
    """Drop the named columns, in one commit."""
    columns = list(req.columns or [])
    dataset = table.open(so, branch=req.branch)
    provenance_guard.refuse_provenance_drop(dataset.schema, columns)
    with column_op("drop_columns", dataset.schema.names):
        version, _ = commit_stamped_keeping_labels(
            table,
            so,
            transaction_properties,
            plan=captured(table, so, lambda handle: handle.drop_columns(columns), branch=req.branch),
            branch=req.branch,
            opened=dataset,
        )
    return AlterTableDropColumnsResponse(version=version)


def filter_internal_metadata(metadata: dict[str, str]) -> dict[str, str]:
    """Drop the platform's reserved keys from metadata a caller will see.

    A caller edits the map and saves it back, and a write that names a reserved key is refused.
    """
    return {k: v for k, v in metadata.items() if not provenance_guard.is_reserved_key(k)}


def user_schema_metadata(schema: pa.Schema) -> dict[str, str]:
    """The schema's own metadata, without the platform's reserved keys."""
    out: dict[str, str] = {}
    for k, v in (schema.metadata or {}).items():
        key = k.decode() if isinstance(k, bytes) else str(k)
        out[key] = v.decode() if isinstance(v, bytes) else str(v)
    return filter_internal_metadata(out)


def update_schema_metadata(
    table: table_claims.DoorTable,
    so: StorageOptions,
    values: dict[str, str | None],
    *,
    branch: str | None = None,
    transaction_properties: dict[str, str],
) -> tuple[dict[str, str], int]:
    """Merge `values` into the table's metadata. A `None` value deletes its key, and a key left out stays as it is.

    Do not make this a replace: the map a caller has read lacks the platform's reserved keys, so replacing with it would
    delete them. This function does not refuse a reserved key in `values`; the caller must.

    Returns:
        The metadata after the update, without the reserved keys, and the version it committed.
    """
    version, _ = commit_stamped(
        table, so, transaction_properties, plan=captured(table, so, lambda handle: handle.update_schema_metadata(values), branch=branch), branch=branch
    )
    committed = table.open_unchecked(so, version=version, branch=recorded_branch(branch))
    return user_schema_metadata(committed.schema), version


def update_field_metadata(
    table: table_claims.DoorTable,
    so: StorageOptions,
    updates: list[dict[str, Any]],
    *,
    branch: str | None = None,
    transaction_properties: dict[str, str],
) -> UpdateFieldMetadataResponse:
    """Merge or replace the metadata of fields, in one commit.

    Args:
        table: The table.
        so: The options that reach the store.
        updates: One entry per field: its `path`, its `metadata`, where a `None` value deletes the key, and `replace` for
            this field alone. When two entries name one path, the last one counts.
        branch: The branch to commit on. `None` is main.
        transaction_properties: Properties to store with the commit.

    Returns:
        The version it committed, and for each path the metadata the request set.

    Raises:
        TableColumnNotFoundError: A path names no field.
        ConcurrentModificationError: Another commit took the version this one was planned on.
        InvalidInputError: Lance refused the update.
    """
    entries = {u["path"]: u for u in updates if u.get("path")}
    field_updates = {path: dict(entry.get("metadata") or {}) for path, entry in entries.items()}
    replacing = {path for path, entry in entries.items() if entry.get("replace")}
    dataset = table.open(so, branch=branch)
    with column_op("update_field_metadata", dataset.schema.names):
        version, _ = commit_stamped(
            table,
            so,
            transaction_properties,
            plan=captured(table, so, lambda handle: _apply_field_metadata(handle, field_updates, replacing=replacing), branch=branch),
            branch=branch,
            opened=dataset,
        )
    # The response model takes no null, so deleted keys are left out.
    fields = {path: {k: v for k, v in meta.items() if v is not None} for path, meta in field_updates.items()}
    return UpdateFieldMetadataResponse(version=version, fields=fields)


def _apply_field_metadata(handle: lance.LanceDataset, field_updates: dict[str, dict[str, str | None]], *, replacing: set[str]) -> None:
    """Apply every update in one Lance call, so that the request commits one version.

    Lance takes one `replace` for the whole call. When any field is to be replaced, the fields to merge are therefore sent
    with all their metadata.
    """
    if not replacing:
        handle.update_field_metadata(field_updates)
        return
    merged = {path: _merged_field_metadata(handle, path, metadata) for path, metadata in field_updates.items() if path not in replacing}
    handle.update_field_metadata({**field_updates, **merged}, replace=True)


def _merged_field_metadata(handle: lance.LanceDataset, path: str, metadata: dict[str, str | None]) -> dict[str, str | None]:
    """The field's metadata with `metadata` merged in. A path that names no field is left for Lance to refuse.

    A `None` value stays in, since a replacing call drops that key too (pylance 13.0.0).
    """
    field = handle.lance_schema.field(path)
    if field is None:
        return metadata
    # pylance's stub does not declare `LanceField.metadata`.
    held = getattr(field, "metadata", None)
    if not isinstance(held, dict):
        raise TypeError(f"pylance answered the metadata of field {path!r} as {type(held).__name__}, not a dict")
    return {**cast("dict[str, str]", held), **metadata}  # Arrow field metadata, which lance leaves untyped
