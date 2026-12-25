"""The column and metadata endpoints of a table. Each commits to the branch the request names, main otherwise."""

from functools import partial
from typing import Annotated, Any, cast

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from lance_namespace import (
    AlterTableAddColumnsRequest,
    AlterTableAddColumnsResponse,
    AlterTableAlterColumnsRequest,
    AlterTableAlterColumnsResponse,
    AlterTableBackfillColumnsRequest,
    AlterTableBackfillColumnsResponse,
    AlterTableDropColumnsRequest,
    AlterTableDropColumnsResponse,
    InvalidInputError,
    ServiceUnavailableError,
    TableColumnNotFoundError,
    UpdateFieldMetadataRequest,
    UpdateFieldMetadataResponse,
    UpdateTableSchemaMetadataResponse,
)

from catalog.api import lineage_deps
from catalog.api.authz import decisions, door_gates
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import (
    DataNamespaceDep,
    DoorTableDep,
    LineageEmitterDep,
    ObjectUuidsDep,
    StorageOptionsDep,
)
from catalog.api.security import CurrentToken
from catalog.core import expression_bounds, formats, provenance_guard
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.core.lineage_emit import (
    ADD_COLUMNS,
    ALTER_COLUMNS,
    DROP_COLUMNS,
    UPDATE_FIELD_METADATA,
    UPDATE_SCHEMA_METADATA,
)
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import schema
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.naming import PLATFORM_PREFIX


async def _require_classifier_for_governance_keys(
    context: AuthzContext,
    *,
    table: ResolvedTable,
    updates: list[dict[str, Any]],
) -> None:
    """Refuse a change of a `rask.*` key unless the caller holds `can_classify` on the table, and `can_apply` on each value.

    `rask.classification` decides whether a table's bytes may be vended raw, so a writer must not be able to clear it
    (ADR 0225). `replace: true` counts as such a change whatever keys the body holds, since it drops every key the body
    does not name.
    """
    replaces = any(update.get("replace") for update in updates)
    touched = sorted({key for update in updates for key in (update.get("metadata") or {}) if key.startswith(PLATFORM_PREFIX)})
    if not touched and not replaces:
        return
    values = {(key, str(v)) for update in updates for key, v in (update.get("metadata") or {}).items() if key.startswith(PLATFORM_PREFIX) and v is not None}
    door_gates.refuse_unnameable_labels(values, door="update_field_metadata")
    await door_gates.require_relation(context, relation="can_classify", obj=fga_ids.table_object(table.require_uuid()))
    # Asked after the table, so a caller with no right on it learns nothing about which values exist. A cleared key names
    # no value, so `can_classify` alone decides a removal.
    for value in sorted({value for _, value in values}):
        await door_gates.require_relation(context, relation="can_apply", obj=fga_ids.addressed_object("classification", value))


async def _sees_the_schema(context: AuthzContext, *, table: ResolvedTable) -> bool:
    """Whether the caller may be shown the table's fields; `False` when OpenFGA cannot be asked.

    `can_classify` admits a caller to the endpoint without showing it the schema, and Lance's refusal of a missing path
    lists the table's fields.
    """
    authz = decisions.authorization(context)
    if authz is None:
        return True
    obj = fga_ids.table_object(table.require_uuid())
    try:
        return await fga_reads.check(authz.client, user=authz.subject, relation="can_get_metadata", obj=obj)
    except ServiceUnavailableError:
        return False


spec_router = APIRouter(prefix="/v1/table", tags=["columns"])


@spec_router.post("/{id}/add_columns", response_model_exclude_none=True)
async def alter_table_add_columns(
    *,
    id: str,
    body: AlterTableAddColumnsRequest,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> AlterTableAddColumnsResponse:
    """Add columns computed from SQL expressions, as one new version of the table.

    A column computed from a classified one also needs `can_classify`. On a table with a classified column, a caller without
    `can_classify` is also refused with 403 for a mistyped expression, and for some that read no classified column, such as
    a lookup in a map.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    expressions = [column.expression for column in body.new_columns or [] if column.expression]
    built = await run_in_threadpool(expression_bounds.refuse_unbounded_expressions, [("new_columns", expression) for expression in expressions])
    judge = await door_gates.label_copy_judge(context, table=table, expressions=expressions)
    stamp = lineage_deps.door_stamp(context.token, ADD_COLUMNS)
    response, readback = await run_in_threadpool(partial(schema.add_columns, table, so, body, built=built, transaction_properties=stamp, judge_copies=judge))
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=context.token,
        operation=ADD_COLUMNS,
        uuids=uuids,
        readback=readback,
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/alter_columns", response_model_exclude_none=True)
async def alter_table_alter_columns(
    *,
    id: str,
    body: AlterTableAlterColumnsRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> AlterTableAlterColumnsResponse:
    """Rename columns, or change their type or nullability, as one new version of the table."""
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    stamp = lineage_deps.door_stamp(token, ALTER_COLUMNS)
    response, readback = await run_in_threadpool(partial(schema.alter_columns, table, so, body, transaction_properties=stamp))
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=token,
        operation=ALTER_COLUMNS,
        uuids=uuids,
        readback=readback,
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/drop_columns", response_model_exclude_none=True)
async def alter_table_drop_columns(
    *,
    id: str,
    body: AlterTableDropColumnsRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> AlterTableDropColumnsResponse:
    """Drop the named columns, as one new version of the table."""
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    stamp = lineage_deps.door_stamp(token, DROP_COLUMNS)
    response, readback = await run_in_threadpool(partial(schema.drop_columns, table, so, body, transaction_properties=stamp))
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=token,
        operation=DROP_COLUMNS,
        uuids=uuids,
        readback=readback,
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/backfill_column", response_model_exclude_none=True, status_code=202)
def alter_table_backfill_columns(
    *, id: str, body: AlterTableBackfillColumnsRequest, table: DoorTableDep, data_ns: DataNamespaceDep, so: StorageOptionsDep
) -> AlterTableBackfillColumnsResponse:
    """Not supported (406): the catalog runs no backfill."""
    # The `dir` backend stubs the operation. One that serves it answers a job id, so the version it writes would have to be
    # announced when the job lands.
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    table.open(so)
    return cast("AlterTableBackfillColumnsResponse", table.write_natively("alter_table_backfill_columns", body, via=data_ns))  # typed by the method's name


@spec_router.post("/{id}/update_field_metadata", response_model_exclude_none=True)
async def update_field_metadata(
    *,
    id: str,
    body: UpdateFieldMetadataRequest,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> UpdateFieldMetadataResponse:
    """Merge or replace the metadata of the named fields, as one new version of the table. A null value deletes its key.

    A body that changes only `rask.*` keys needs `can_classify` on the table. Any other change needs `can_write_data`, and
    `can_classify` too when the body also changes a `rask.*` key or sets `replace`. Each `rask.*` value set needs
    `can_apply` on that classification. A field the table does not have is refused with 404. A key that changes how Lance
    reads a column, such as `lance-encoding:packed`, is refused with 400 once the table holds rows.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    updates = [u.model_dump() for u in (body.updates or [])]
    await _require_classifier_for_governance_keys(context, table=table.resolved, updates=updates)
    try:
        response, readback = await run_in_threadpool(
            partial(
                schema.update_field_metadata,
                table,
                so,
                updates,
                branch=body.branch,
                transaction_properties=lineage_deps.door_stamp(context.token, UPDATE_FIELD_METADATA),
            )
        )
    except TableColumnNotFoundError:
        if await _sees_the_schema(context, table=table.resolved):
            raise
        named = ", ".join(sorted({str(update["path"]) for update in updates if update.get("path")}))
        raise TableColumnNotFoundError(f"update_field_metadata: a field this request names is not on the table ({named})") from None
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=context.token,
        operation=UPDATE_FIELD_METADATA,
        uuids=uuids,
        readback=readback,
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/schema_metadata/update")
async def update_table_schema_metadata(
    *,
    id: str,
    body: dict[str, Any],
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    branch_named: Annotated[str | None, Query(alias="branch", description="The branch to write; omit for main.")] = None,
) -> JSONResponse:
    """Merge a map of string values into the table's schema metadata, and answer the whole map as it stands afterwards.

    The body is the map itself, or `{"metadata": {...}}` with an optional `id` and `branch` beside it. A key left out is
    kept, and a key set to null is deleted. The change is one new version of the table.

    A body branch that differs from the query's is refused with 400. So is a key under `lineage.*` or `rask.*`, set or
    null, and a key that turns on a Lance feature the catalog does not serve.
    """
    segments = parse_identifier(id)
    nested = body.get("metadata")
    if isinstance(nested, dict):
        raw_id = body.get("id")
        reconcile_body_id(segments, raw_id if isinstance(raw_id, list) else None)
        raw_branch = body.get("branch")
        branch = raw_branch if isinstance(raw_branch, str) and raw_branch else branch_named
        if branch_named is not None and branch != branch_named:
            raise InvalidInputError(f"the body names branch {branch!r} and the query branch {branch_named!r}; name one")
        raw = nested
    else:
        # The body is the map itself, so a key named `id` or `branch` in it is the caller's own metadata.
        branch = branch_named
        raw = body
    # A null must stay `None`: `str` would write the text "None" where the caller asked for a deletion.
    values: dict[str, str | None] = {str(k): None if v is None else str(v) for k, v in raw.items()}
    # Nulls are judged too: deleting `lineage.dataset_id` would erase the name the catalog stamped on the table.
    provenance_guard.refuse_reserved_keys(values, door="schema_metadata/update")
    formats.refuse_flag_locking_keys([key for key, value in values.items() if value is not None], door="schema_metadata/update")
    response: UpdateTableSchemaMetadataResponse
    # Written on an opened handle, because the native operation ignores the branch and would write main.
    updated, readback = await run_in_threadpool(
        partial(schema.update_schema_metadata, table, so, values, branch=branch, transaction_properties=lineage_deps.door_stamp(token, UPDATE_SCHEMA_METADATA))
    )
    response = UpdateTableSchemaMetadataResponse(metadata=updated)
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=token,
        operation=UPDATE_SCHEMA_METADATA,
        uuids=uuids,
        readback=readback,
        branch=branch,
    )
    # The map alone, as the spec says of REST: pylance's client fails to parse anything around it, after the commit.
    return JSONResponse(content=response.metadata or {})
