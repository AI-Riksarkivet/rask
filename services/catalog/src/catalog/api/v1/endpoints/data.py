"""The endpoints that read and write a table's rows."""

import json
import logging
import re
from collections.abc import Callable
from typing import Annotated, Final

import lance
from fastapi import APIRouter, Body, Header, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from lance_namespace import (
    AnalyzeTableQueryPlanRequest,
    CountTableRowsRequest,
    CreateTableResponse,
    DeleteFromTableRequest,
    DeleteFromTableResponse,
    InsertIntoTableRequest,
    InsertIntoTableResponse,
    InvalidInputError,
    MergeInsertIntoTableRequest,
    MergeInsertIntoTableResponse,
    QueryTableRequest,
    QueryTableResponse,
    UnsupportedOperationError,
    UpdateTableRequest,
    UpdateTableResponse,
)
from lance_namespace_urllib3_client.models import QueryTableRequestColumns
from pydantic import BaseModel, StringConstraints

from catalog.api import idempotency as idem
from catalog.api import lineage_deps, table_create
from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import (
    DatabaseDep,
    DataNamespaceDep,
    DoorTableDep,
    LineageEmitterDep,
    NamespaceDep,
    NamespaceRootDep,
    ObjectUuidsDep,
    ResolverDep,
    RunDep,
    SettingsDep,
    StorageOptionsDep,
)
from catalog.api.query_bodies import AnalyzeBody, CountBody, ExplainBody, QueryBody, columns_named
from catalog.api.rask_params import RaskDataBase, RaskExternalBlobBase
from catalog.api.security import Caller, CurrentToken
from catalog.core import encoding, expression_bounds, expression_reads, formats, lance_refusals, provenance_guard, query_bounds, version_retention
from catalog.core.formats import reject_unsupported_properties
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.core.lineage_emit import DELETE, INSERT, MERGE_INSERT, OVERWRITE_TABLE, UPDATE
from catalog.core.modes import CreateMode, InsertMode
from catalog.core.run_context import IDEMPOTENCY_KEY_PROPERTY
from catalog.core.serialization import dump
from catalog.core.storable import MAX_INTEGER
from catalog.schemas import TableChangesRequest
from catalog.services import blob_serving
from catalog.services.tables import reads, writes
from catalog.services.tables.commits import CommittedUnderKey, KeyFence
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import about_table, audit_read
from lakehouse.governed.door_caller import caller_subject


log = logging.getLogger(__name__)


ARROW_FILE = "application/vnd.apache.arrow.file"

_OCTET_STREAM = "application/octet-stream"


class ArrowFileResponse(Response):
    """An Arrow IPC file, named as an endpoint's `response_class` so that the OpenAPI document does not say JSON.

    `responses=` alone would leave JSON listed beside it.
    """

    media_type = ARROW_FILE


class OctetStreamResponse(Response):
    """Arbitrary bytes, named as a `response_class` for the same reason."""

    media_type = _OCTET_STREAM


spec_router = APIRouter(prefix="/v1/table", tags=["data"])
#: The operations the Lance Namespace specification does not define.
management_router = APIRouter(prefix="/management/v1/table", tags=["data-management"])


@spec_router.post("/{id}/create", response_model_exclude_none=True)
async def create_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    context: AuthzContextDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    so: StorageOptionsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    mode: str | None = None,
    properties: str | None = None,
    storage_options: Annotated[str | None, Query(description="Not accepted: a request that sends it is refused with 400.")] = None,
    data_base: RaskDataBase = [],  # noqa: B006 — FastAPI Query default, not mutated
    external_blob_base: RaskExternalBlobBase = None,
) -> CreateTableResponse:
    """Create a table from the rows of an Arrow IPC stream.

    Requires `can_create_table` on the namespace; the caller becomes the table's owner. `mode` says what happens when the
    table exists: `Create`, the default, is refused with 409, `ExistOk` keeps it unchanged, and `Overwrite`, which needs
    `can_drop` on the table, replaces its rows and schema in a new version, keeping its grants and earlier versions. A
    protected table can be overwritten, since protection only stops a drop. `properties` is a JSON object of strings.

    `data_base`, which may be repeated, spreads the table's files over other buckets, and `external_blob_base` names one
    location its blob columns may point into. The catalog must have approved each.

    The `x-rask-*` headers name the run that writes the table and the tables it read. A namespace may require them.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request, and with 409 (code 14) when it is not known
    whether an `Overwrite` sent under it was written: read the table, then use a new key.

    Refused with 400 when the body is not an Arrow IPC stream, when `storage_options` are sent, or when the properties
    ask for a format other than Lance, and with 404 when the namespace does not exist or the caller cannot see it (403
    where the caller sees nothing above it).
    """
    # The request is checked before its key is claimed, so an invalid one claims none.
    create_mode = CreateMode.parse(mode)
    if storage_options is not None:
        raise InvalidInputError(
            "storage_options are not accepted on create: the catalog writes with its own credential and vends one for "
            "direct access through DescribeTable or DeclareTable"
        )
    shape = table_create.parse_create_shape(
        settings=context.settings,
        data_base=data_base,
        external_blob_base=external_blob_base,
        properties=properties,
    )
    table = await run_in_threadpool(writes.read_arrow_body, data, max_bytes=context.settings.max_body_bytes)
    # The payload's schema and field metadata become the table's, so a reserved key in them would forge provenance.
    provenance_guard.refuse_reserved_keys((table.schema.metadata or {}).keys(), door="create payload")
    formats.refuse_flag_locking_keys((table.schema.metadata or {}).keys(), door="create payload")
    encoding.require_valid_field_encoding(table.schema)
    namespace = parse_identifier(id)[:-1]
    if (labels := provenance_guard.field_labels(table.schema)) and (parent := await resolver.object("namespace", namespace)) is not None:
        await door_gates.require_classifier_to_set_labels(context, door="create", obj=parent, label=fga_ids.canonical_object_id(namespace), labels=labels)
    converge = await keyed.begin(
        target=fga_ids.canonical_object_id(parse_identifier(id)), takeover="unknown" if create_mode is CreateMode.OVERWRITE else announcer.landed
    )
    if converge.replay is not None:
        return CreateTableResponse.model_validate(converge.replay.body)

    response = await table_create.create_governed_table(
        context=context,
        id=id,
        ns=ns,
        root=root,
        emitter=emitter,
        uuids=uuids,
        announcer=announcer,
        resolver=resolver,
        database=database,
        so=so,
        table=table,
        mode=create_mode,
        shape=shape,
        data_base=data_base,
        run=run,
        converge=converge,
    )
    await converge.remember(200, response)
    return response


@spec_router.post("/{id}/insert", response_model_exclude_none=True)
async def insert_into_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    mode: str | None = None,
    branch: Annotated[str | None, Query(description="The branch to insert into, or main when omitted.")] = None,
) -> InsertIntoTableResponse:
    """Insert the rows of an Arrow IPC stream into a table.

    Requires `can_write_data` on the table. `mode` is `append`, the default, or `overwrite`, which removes every row of the
    branch first and keeps the table's schema. A protected table can be overwritten, since protection only stops a drop.
    Columns are matched by name and cast to the table's types.

    The commit records the caller and the run named by the `x-rask-*` headers.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response and writes nothing. The key is refused with 400 for any other request.

    Refused with 400 when the body is not an Arrow IPC stream, when it lacks a column of the table or has another one,
    and when a value cannot be cast; and with 404 when the branch does not exist, and when the table does not or the
    caller cannot see it (403 where the caller sees nothing above it).
    """
    segments = parse_identifier(id)
    insert_mode = InsertMode.parse(mode)
    data = await run_in_threadpool(writes.coerce_insert_arrow, table, so, data, branch=branch, max_bytes=settings.max_body_bytes, mode=insert_mode)
    req = InsertIntoTableRequest(id=segments, mode=insert_mode.value, branch=branch)
    converge, answered = await _keyed_table_write(keyed, mode=insert_mode.value, segments=segments, branch=branch, answer=InsertIntoTableResponse)
    if answered is not None:
        return answered
    declared = await lineage_deps.declare_inputs(database=database, resolver=resolver, run=run, table=table)
    # Waited for in the event loop, so a writer waiting for its commit turn holds no request thread.
    await table.wait_for_turn_in_loop(version_retention.recorded_branch(branch))
    response, landed_before = await _keyed_commit(
        converge,
        InsertIntoTableResponse,
        lambda fence: writes.insert_into_table(
            table,
            so,
            req,
            data=data,
            max_bytes=settings.max_body_bytes,
            transaction_properties=_keyed_stamp(
                converge, lineage_deps.door_stamp(token, OVERWRITE_TABLE if insert_mode is InsertMode.OVERWRITE else INSERT, run)
            ),
            fence=fence,
        ),
        keyed=keyed,
    )
    if landed_before:
        return response
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=token,
        operation=OVERWRITE_TABLE if insert_mode is InsertMode.OVERWRITE else INSERT,
        uuids=uuids,
        # Read back at this version, since another write may have landed after it, and each branch counts its own.
        pin_version=response.version,
        branch=branch,
        run=run,
        declared=declared,
    )
    return response


async def _keyed_table_write[R: BaseModel](
    keyed: idem.KeyedDoor, *, segments: list[str], branch: str | None, answer: type[R], mode: str | None = None
) -> tuple[idem.Converge, R | None]:
    """Claim the request's `Idempotency-Key` for a write, and return the answer it already has, or `None` to write.

    The key is bound to the endpoint, table, branch and mode, and refused on any other.
    """
    moded = "" if mode is None else f" mode={mode}"
    converge = await keyed.begin_write(
        target=fga_ids.canonical_object_id(segments), qualifier=f"{moded} branch={version_retention.recorded_branch(branch) or ''}"
    )
    return converge, None if converge.replay is None else answer.model_validate(converge.replay.body)


async def _keyed_commit[R: BaseModel](
    converge: idem.Converge, answer: type[R], write: Callable[[KeyFence | None], R], *, keyed: idem.KeyedDoor
) -> tuple[R, bool]:
    """Run `write` under the request's key and record its answer.

    Returns:
        The answer, and whether an earlier attempt under the key had already committed the write. Nothing is written then,
        and the answer is the one that commit carries.
    """
    try:
        response = await run_in_threadpool(write, converge.fence())
    except CommittedUnderKey as landed:
        response = answer.model_validate({**landed.answer, "version": landed.version})
        await converge.remember(200, response)
        keyed.record_replay()
        return response, True
    # Recorded before the write is announced, so that a retry after a failed announcement does not write again.
    await converge.remember(200, response)
    return response, False


def _keyed_stamp(converge: idem.Converge, stamp: dict[str, str]) -> dict[str, str]:
    """The stamp with the request's key in it, by which a retry finds the commit."""
    return stamp if converge.mark is None else {**stamp, IDEMPOTENCY_KEY_PROPERTY: converge.mark}


MergeKeyQuery = Annotated[
    list[Annotated[str, StringConstraints(min_length=1)]],
    Query(
        min_length=1,
        description=(
            "The column to match rows on, as a field path. Repeat the parameter to match on several columns: a row matches only when all of them are equal."
        ),
    ),
]


@spec_router.post("/{id}/merge_insert", response_model_exclude_none=True)
async def merge_insert_into_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    run: RunDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    data: Annotated[bytes, Body(media_type=ARROW_STREAM_MEDIA_TYPE)],
    on: MergeKeyQuery,
    when_matched_update_all: bool | None = None,
    when_matched_update_all_filt: str | None = None,
    when_not_matched_insert_all: bool | None = None,
    when_not_matched_by_source_delete: bool | None = None,
    when_not_matched_by_source_delete_filt: str | None = None,
    timeout: str | None = None,  # noqa: ASYNC109 — the specification's own parameter
    use_index: bool | None = None,
    branch: Annotated[str | None, Query(description="The branch to merge into, or main when omitted.")] = None,
) -> MergeInsertIntoTableResponse:
    """Merge the rows of an Arrow IPC stream into a table, matching rows by the `on` columns.

    Requires `can_write_data` on the table. The `when_*` parameters choose what happens to rows that match, rows only the
    request has and rows only the table has; each `_filt` is a SQL condition that narrows the one before it. No index is
    built.

    The commit records the caller and the run named by the `x-rask-*` headers.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response and writes nothing. The key is refused with 400 for any other request.

    A merge that updates rows and leaves columns of the table out reads those columns, unless an index on the `on` column
    finds the rows. Send every column to have it read none. `when_not_matched_by_source_delete_filt` reads the columns it
    names for the whole table.

    Refused with 400 when the body is not an Arrow IPC stream, a parameter is not valid, or the merge would take more memory
    than one request may, 404 when the branch does not exist, and when the table does not or the caller cannot see it (403
    where the caller sees nothing above it), and 406 when `timeout` is sent, which is not supported. The problem body of a
    merge refused for its size gives the most rows that fit as `rows_that_fit`, when any do.
    """
    segments = parse_identifier(id)
    if timeout is not None:
        raise UnsupportedOperationError("timeout cannot be served: the catalog commits a merge under its own commit turn and attempt budget; omit it")
    req = MergeInsertIntoTableRequest(
        id=segments,
        on=list(on),
        when_matched_update_all=when_matched_update_all,
        when_matched_update_all_filt=when_matched_update_all_filt,
        when_not_matched_insert_all=when_not_matched_insert_all,
        when_not_matched_by_source_delete=when_not_matched_by_source_delete,
        when_not_matched_by_source_delete_filt=when_not_matched_by_source_delete_filt,
        use_index=use_index,
        branch=branch,
    )
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=branch, answer=MergeInsertIntoTableResponse)
    if answered is not None:
        return answered
    declared = await lineage_deps.declare_inputs(database=database, resolver=resolver, run=run, table=table)
    response, landed_before = await _keyed_commit(
        converge,
        MergeInsertIntoTableResponse,
        lambda fence: writes.merge_insert_into_table(
            table,
            so,
            req,
            data=data,
            max_bytes=settings.max_body_bytes,
            transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(token, MERGE_INSERT, run)),
            fence=fence,
        ),
        keyed=keyed,
    )
    if landed_before:
        return response
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=token,
        operation=MERGE_INSERT,
        uuids=uuids,
        pin_version=response.version,
        branch=branch,
        run=run,
        declared=declared,
    )
    return response


@spec_router.post("/{id}/update", response_model_exclude_none=True)
async def update_table(
    *,
    id: str,
    body: UpdateTableRequest,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> UpdateTableResponse:
    """Update the rows of a table that match a condition.

    Requires `can_write_data` on the table, and `can_classify` when an expression reads a classified column, since the copy
    would carry no classification. An update that matches no row writes no version.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response and writes nothing. The key is refused with 400 for any other request.

    Refused with 400 when an expression is not valid, the condition reads a column of values too large for one request, or
    the rows that match would take more memory than one request may, 404 when the branch does not exist, and when the table
    does not or the caller cannot see it (403 where the caller sees nothing above it), and 406 when `properties` are sent,
    which an update cannot keep. An update writes every column of a row again. The problem body of one refused for the rows
    that match gives the most that fit as `rows_that_fit`, when any do.
    """
    reject_unsupported_properties(body.properties)
    formats.refuse_properties_kept_nowhere(body.properties, door="update")
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    expressions = [expression for _, expression in body.updates or []]
    # Before the classification check, which has Lance plan each expression.
    await run_in_threadpool(
        expression_bounds.refuse_unbounded_expressions, [("predicate", body.predicate), *(("updates", expression) for expression in expressions)]
    )
    await door_gates.require_classifier_to_copy_a_label(context, table=table, so=so, branch=body.branch, expressions=expressions)
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=body.branch, answer=UpdateTableResponse)
    if answered is not None:
        return answered
    response, landed_before = await _keyed_commit(
        converge,
        UpdateTableResponse,
        lambda fence: writes.update_table(
            table, so, body, transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(context.token, UPDATE)), fence=fence
        ),
        keyed=keyed,
    )
    if landed_before or response.updated_rows == 0:
        return response
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=context.token,
        operation=UPDATE,
        uuids=uuids,
        pin_version=response.version,
        branch=body.branch,
    )
    return response


@spec_router.post("/{id}/delete", response_model_exclude_none=True)
async def delete_from_table(
    *,
    id: str,
    body: DeleteFromTableRequest,
    keyed: idem.KeyedDoorDep,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> DeleteFromTableResponse:
    """Delete the rows of a table that match a condition.

    Requires `can_write_data` on the table. The rows stay readable in the table's earlier versions.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response and writes nothing. The key is refused with 400 for any other request.

    Refused with 400 when the condition is not valid or reads a column of values too large for one request, and with 404 when
    the branch does not exist, and when the table does not or the caller cannot see it (403 where the caller sees nothing
    above it).
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    converge, answered = await _keyed_table_write(keyed, segments=segments, branch=body.branch, answer=DeleteFromTableResponse)
    if answered is not None:
        return answered
    response, landed_before = await _keyed_commit(
        converge,
        DeleteFromTableResponse,
        lambda fence: writes.delete_from_table(
            table, so, body, transaction_properties=_keyed_stamp(converge, lineage_deps.door_stamp(token, DELETE)), fence=fence
        ),
        keyed=keyed,
    )
    if landed_before:
        return response
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=token,
        operation=DELETE,
        uuids=uuids,
        pin_version=response.version,
        branch=body.branch,
    )
    return response


# One range of bytes. RFC 9110 lets a server ignore any other form, and it is then answered in full.
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(header: str | None) -> tuple[int | None, int | None] | None:
    """The first and last byte a `Range` header asks for, both inclusive, or `None` to answer in full.

    `bytes=a-` is `(a, None)`. `bytes=-n`, the last n bytes, is `(None, n)`.
    """
    if not header:
        return None
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:
        return None, int(last)
    if not last:
        return int(first), None
    lo, hi = int(first), int(last)
    return None if hi < lo else (lo, hi)


def _serves(media_type: str) -> dict[int | str, dict[str, object]]:
    """The `responses=` of an endpoint that answers bytes, which OpenAPI writes as a binary string."""
    return {200: {"content": {media_type: {"schema": {"type": "string", "format": "binary"}}}}}


_BLOB_RESPONSES: Final[dict[int | str, dict[str, object]]] = {
    **_serves(_OCTET_STREAM),
    206: {
        "description": "The bytes a `Range` asked for, with `Content-Range`.",
        "content": {_OCTET_STREAM: {"schema": {"type": "string", "format": "binary"}}},
    },
    204: {"description": "The row holds no value: a null blob, which an empty payload's 200 is not."},
    416: {"description": "No byte the `Range` names lies in the payload; `Content-Range` gives its size."},
}


@management_router.get("/{id}/blobs", responses=_BLOB_RESPONSES, response_class=OctetStreamResponse)
async def read_table_blob(
    *,
    id: str,  # noqa: ARG001
    table: DoorTableDep,
    so: StorageOptionsDep,
    column: Annotated[str, Query(min_length=1)],
    row: Annotated[int, Query(ge=0, le=MAX_INTEGER)],
    version: Annotated[int | None, Query(ge=1, le=MAX_INTEGER)] = None,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    token: CurrentToken = None,
    if_range: Annotated[str | None, Header(alias="If-Range")] = None,
) -> Response:
    """Return the bytes of one blob, without needing storage credentials.

    Requires `can_read_data` on the table. `column` names a blob column, or a blob inside a struct by its path, such as
    `shot.raw`; a name that holds a dot is written in backticks. `row` is the row's position in the version read, counted
    from 0. Positions change between versions, so name a `version` to read the same row again; without one the latest is
    read.

    `Range` takes one range of bytes. To resume a download, send the response's `ETag` back as `If-Range`: if the table has
    changed, the whole blob is sent. To read many blobs, get storage credentials for the table and read them with Lance,
    which plans them together.

    Refused with 400 when the column holds no blobs, when it holds them in a list or when the row does not exist, and with
    404 when the table, version or column does not exist.
    """
    blob = await run_in_threadpool(
        blob_serving.read_blob,
        table,
        so,
        column=column,
        row=row,
        version=version,
        range_spec=_parse_range(range_header),
        if_range=if_range,
    )
    # Before the 416, which also tells the caller the blob's size.
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=blob.version,
        columns=[column],
        row=row,
        offset=blob.start,
        length=blob.length,
    )
    if blob.null:
        return Response(status_code=204, headers={"ETag": blob.etag})
    headers = {"Accept-Ranges": "bytes", "ETag": blob.etag}
    if not blob.satisfiable:
        headers["Content-Range"] = f"bytes */{blob.size}"
        return Response(status_code=416, headers=headers)
    headers["Content-Length"] = str(blob.length)
    if blob.ranged:
        headers["Content-Range"] = f"bytes {blob.start}-{blob.end}/{blob.size}"
    return StreamingResponse(
        blob.chunks(),
        status_code=206 if blob.ranged else 200,
        media_type=_OCTET_STREAM,
        headers=headers,
    )


def _column_names(columns: QueryTableRequestColumns | None) -> list[str] | None:
    """The columns a request reads, an alias by the column behind it, or `None` for every column."""
    if columns is None:
        return None
    if columns.column_names:
        return columns.column_names
    if columns.column_aliases:
        return list(columns.column_aliases.values())
    return None


def _refuse_unbounded_expressions(query: QueryTableRequest | AnalyzeTableQueryPlanRequest, *, within: str = "") -> list[expression_bounds.Built]:
    """Refuse a query whose filter or aliases could exhaust the process, naming the field under `within`.

    `column_names` needs no check: Lance reads each as a field path (pylance 15.0.0).

    Returns:
        What the filter builds, then what each alias builds.
    """
    aliases = (query.columns.column_aliases if query.columns else None) or {}
    return expression_bounds.refuse_unbounded_expressions(
        [(f"{within}filter", query.filter), *((f"{within}columns.column_aliases", expression) for expression in aliases.values())]
    )


def _refuse_large_values(
    dataset: lance.LanceDataset, query: QueryTableRequest | AnalyzeTableQueryPlanRequest, built: list[expression_bounds.Built], *, within: str = ""
) -> None:
    """Refuse a query whose filter or aliases read more of a table's large values at once than one request may hold.

    Lance evaluates an alias over the rows it answers and skips, not over the table (pylance 15.0.0). Call this before
    `find_the_skipped_rows_too`, which adds the skipped rows to `k`.
    """
    condition, *aliases = built
    answered = (query.k + (query.offset or 0)) * max(1, len(query.vector.multi_vector or []))
    with lance_refusals.caller_query("invalid query", dataset):
        expression_reads.refuse_a_scan_past_the_budget(dataset, f"{within}filter", condition)
        for alias in aliases:
            expression_reads.refuse_a_scan_past_the_budget(dataset, f"{within}columns.column_aliases", alias, rows=answered)


def _refuse_a_text_query_no_plan_shows(query: QueryTableRequest | AnalyzeTableQueryPlanRequest) -> None:
    """Refuse the plan of a text query. Lance plans a scan of the table in its place (pylance 15.0.0).

    Raises:
        UnsupportedOperationError: The query holds a text query.
    """
    text = query.full_text_query
    if text is not None and (text.string_query is not None or text.structured_query is not None):
        raise UnsupportedOperationError("Lance leaves a full_text_query out of the plan it answers, so this door has no plan of it; send the query itself")


def _reader(token: Caller | None) -> str:
    """The caller, or the service itself when authentication is off."""
    return caller_subject(token)


@spec_router.post(
    "/{id}/query",
    responses=_serves(ARROW_FILE),
    response_class=ArrowFileResponse,
)
def query_table(
    *,
    id: str,
    body: QueryBody,
    table: DoorTableDep,
    data_ns: DataNamespaceDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken = None,
) -> Response:
    """Run a query on a table and return the matching rows as an Arrow IPC file.

    Requires `can_read_data` on the table. The answer is built in memory, so its size is limited: page with `k` and
    `offset`, or read a whole table through its changes or with storage credentials. A vector search counts the rows it
    skips against the limit too, and one with several query vectors counts `k` rows for each and takes no `offset`. A vector
    search with a `filter` takes an `offset` only with `prefilter: true`: a filter that runs after the search leaves some of
    the rows found, and the offset would skip rows that no page has held.

    Refused with 400 when `k` is 0 or its rows would exceed the limit, when the filter or an alias reads a column of values
    too large for one request, when the query is not valid, and when it holds a field the operation does not define or two
    options that exclude each other; with 404 when the table, the version or a column the query names does not exist; and
    with 406 for what Lance does not run, and for a branch other than main, which queries do not support. The problem body
    of a query refused for the size of its answer gives the largest `k` that fits as `rows_that_fit`.
    """
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="query_table")
    built = _refuse_unbounded_expressions(body)
    # Opening the table checks the storage locations its version names. The native query opens it again unchecked, so it is
    # held to that version: a location added since could otherwise answer another table's rows.
    judged = table.open(so, version=body.version)
    query_bounds.refuse_an_unbounded_result(judged, body, max_bytes=settings.query_max_response_mb << 20)
    _refuse_large_values(judged, body, built)
    query_bounds.find_the_skipped_rows_too(body)
    body.version = int(judged.version)
    with lance_refusals.caller_query("invalid query", judged, columns=columns_named(body)):
        response = table.read_natively("query_table", body, via=data_ns)
    if not isinstance(response, QueryTableResponse) or not isinstance(response.data, bytes):
        raise TypeError(f"query_table must answer a QueryTableResponse carrying Arrow bytes, got {type(response).__name__}: {response!r:.200}")
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=body.version,
        columns=_column_names(body.columns),
    )
    return Response(content=response.data, media_type=ARROW_FILE)


@management_router.post("/{id}/changes", responses=_serves(ARROW_FILE), response_class=ArrowFileResponse)
def read_table_changes(*, id: str, body: TableChangesRequest, table: DoorTableDep, so: StorageOptionsDep, token: CurrentToken = None) -> Response:  # noqa: ARG001
    """Return the rows that changed after one version and up to another, as an Arrow IPC file.

    Requires `can_read_data` on the table. The range leaves out `begin_version` and includes `end_version`, which is the
    latest version when omitted. `kind` chooses the rows inserted, updated or deleted; for deleted rows only their row ids
    are answered. Every row is read as it is at the end of the range. The file is streamed and has no size limit.

    Refused with 400 when `begin_version` is negative or after the end, or when the range starts after version 0 and
    holds more than 1000 versions, 404 when the table, branch or version does not exist, and 409 (code 19) when the
    changes cannot be told: the table was created without stable row ids, a version of the range has been cleaned up,
    or one replaced the whole table or rewrote a column in place. In the last two cases, start again from
    `begin_version` 0, which answers every row as inserted.
    """
    end, data = reads.read_changes(
        table, so, begin_version=body.begin_version, end_version=body.end_version, kind=body.kind, columns=body.columns, branch=body.branch
    )
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=end,
        columns=body.columns,
        change_kind=body.kind,
    )
    # Returned, not yielded: a refusal raised inside a generator endpoint reaches the caller as a 200 with an empty body.
    return StreamingResponse(data, media_type=ARROW_FILE)


@spec_router.post("/{id}/count_rows")
def count_table_rows(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    body: CountBody = None,
    token: CurrentToken = None,
) -> int:
    """Count the rows of a table, answered as a bare number.

    Requires `can_read_data` on the table. `predicate` counts only the rows matching a SQL condition, and `version` and
    `branch` choose what is counted. Refused with 400 when the condition is not valid or the body holds a field the
    operation does not define, with 404 when the table, the version, the branch or a column of the condition does not
    exist, and with 406 for a condition Lance does not run.
    """
    req = body or CountTableRowsRequest()
    req.id = reconcile_body_id(parse_identifier(id), req.id)
    counted = reads.count_rows(table, so, req)
    audit_read(subject=_reader(token), **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid), version=counted.version)
    return counted.count


@spec_router.post("/{id}/explain_plan")
def explain_table_query_plan(*, id: str, body: ExplainBody, table: DoorTableDep, so: StorageOptionsDep, token: CurrentToken = None) -> Response:
    """Return the plan of a query without running it, as a JSON string.

    Requires `can_read_data` on the table. Refused with 400 when the query is not valid, holds a field the operation does
    not define, has a filter or an alias that the query door would refuse for the size of the values it reads, or is a
    vector search with an `offset` and a `filter` but without `prefilter: true`, with 404 when the table, the version or a
    column the query names does not exist, and with 406 for a text query, which Lance leaves out of a plan, and for a branch
    other than main.
    """
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    # The request can name a branch in two places.
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="explain_table_query_plan")
    reads.refuse_a_branch_this_door_cannot_honour(body.query.branch, door="explain_table_query_plan")
    _refuse_a_text_query_no_plan_shows(body.query)
    built = _refuse_unbounded_expressions(body.query, within="query.")
    judged = table.open(so, version=body.query.version)
    _refuse_large_values(judged, body.query, built, within="query.")
    query_bounds.find_the_skipped_rows_too(body.query)
    body.query.version = int(judged.version)
    with lance_refusals.caller_query("invalid query", judged, columns=columns_named(body.query)):
        result = table.read_natively("explain_table_query_plan", body)
    # The specification answers a JSON string, and its Rust client refuses `text/plain`.
    plan = result if isinstance(result, str) else json.dumps(dump(result))
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=body.query.version,
        columns=_column_names(body.query.columns),
    )
    return JSONResponse(content=plan)


@spec_router.post("/{id}/analyze_plan")
def analyze_table_query_plan(
    *,
    id: str,
    body: AnalyzeBody,
    table: DoorTableDep,
    data_ns: DataNamespaceDep,
    settings: SettingsDep,
    so: StorageOptionsDep,
    token: CurrentToken = None,
) -> Response:
    """Run a query and return its plan with the measured cost of each step, as a JSON string.

    Requires `can_read_data` on the table. The query is held to the same size limits as one that returns rows. Refused with
    400 when it exceeds one, is not valid, holds a field the operation does not define, or is a vector search with an
    `offset` and a `filter` but without `prefilter: true`, with 404 when the table, the version or a column the query names
    does not exist, and with 406 for a text query, which Lance leaves out of a plan, and for a branch other than main. The
    problem body of a query refused for its size gives the largest `k` that fits as `rows_that_fit`.
    """
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    reads.refuse_a_branch_this_door_cannot_honour(body.branch, door="analyze_table_query_plan")
    _refuse_a_text_query_no_plan_shows(body)
    built = _refuse_unbounded_expressions(body)
    judged = table.open(so, version=body.version)
    query_bounds.refuse_an_unbounded_result(judged, body, max_bytes=settings.query_max_response_mb << 20)
    _refuse_large_values(judged, body, built)
    query_bounds.find_the_skipped_rows_too(body)
    body.version = int(judged.version)
    with lance_refusals.caller_query("invalid query", judged, columns=columns_named(body)):
        result = table.read_natively("analyze_table_query_plan", body, via=data_ns)
    plan = result if isinstance(result, str) else json.dumps(dump(result))
    audit_read(
        subject=_reader(token),
        **about_table(fga_ids.canonical_object_id(table.segments), table.resolved.uuid),
        version=body.version,
        columns=_column_names(body.columns),
    )
    return JSONResponse(content=plan)
