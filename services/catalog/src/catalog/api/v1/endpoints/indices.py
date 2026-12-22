"""The table index endpoints.

The catalog builds no index (ADR 0162): a build reads a whole column, so it runs on the caller's compute and is
committed through `version/create`.
"""

from functools import partial
from typing import Annotated, cast

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    CreateTableIndexRequest,
    CreateTableIndexResponse,
    CreateTableScalarIndexResponse,
    DescribeTableIndexStatsRequest,
    DescribeTableIndexStatsResponse,
    DropTableIndexRequest,
    DropTableIndexResponse,
    InvalidInputError,
    ListTableIndicesRequest,
    ListTableIndicesResponse,
    UnsupportedOperationError,
)

from catalog.api import lineage_deps
from catalog.api.dependencies import DoorTableDep, LineageEmitterDep, ObjectUuidsDep, StorageOptionsDep
from catalog.api.pagination import page_limit
from catalog.api.security import CurrentToken
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.core.lineage_emit import DROP_INDEX
from catalog.services.tables import reads, versions, writes


spec_router = APIRouter(prefix="/v1/table", tags=["index"])


_BUILD_IT_YOURSELF = (
    "the catalog builds no index. Build it on your own compute: open the table through this catalog and call pylance's "
    "create_index or create_scalar_index; the commit goes through version/create, which judges it"
)


def _index_named(index_name: str, body_name: str | None) -> str:
    """The index the path names.

    Raises:
        InvalidInputError: The body names another index.
    """
    if body_name and body_name != index_name:
        raise InvalidInputError(f"request body index_name {body_name!r} does not match the path's index {index_name!r}")
    return index_name


@spec_router.post("/{id}/create_index", response_model_exclude_none=True)
def create_table_index(id: str, body: CreateTableIndexRequest) -> CreateTableIndexResponse:
    """Not supported (406): build the vector index on your own compute, by calling pylance's `create_index` on the table.

    Open the table through this catalog, and pylance commits the index through `POST /v1/table/{id}/version/create`.
    """
    reconcile_body_id(parse_identifier(id), body.id)
    raise UnsupportedOperationError(_BUILD_IT_YOURSELF)


@spec_router.post("/{id}/create_scalar_index", response_model_exclude_none=True)
def create_table_scalar_index(id: str, body: CreateTableIndexRequest) -> CreateTableScalarIndexResponse:
    """Not supported (406): build the index on your own compute, by calling pylance's `create_scalar_index` on the table.

    Open the table through this catalog, and pylance commits the index through `POST /v1/table/{id}/version/create`.
    """
    reconcile_body_id(parse_identifier(id), body.id)
    raise UnsupportedOperationError(_BUILD_IT_YOURSELF)


@spec_router.post("/{id}/index/list", response_model_exclude_none=True)
def list_table_indices(
    *,
    id: str,
    table: DoorTableDep,
    body: ListTableIndicesRequest | None = None,
) -> ListTableIndicesResponse:
    """List the indices of the table's main branch, a page at a time.

    `page_token`, `limit` and `version` are read from the request body and refused in the query. A `branch` is refused with
    406.
    """
    # The native operation answers from main whatever branch it is given.
    asked = body or ListTableIndicesRequest()
    segments = reconcile_body_id(parse_identifier(id), asked.id)
    req = ListTableIndicesRequest(id=segments, page_token=asked.page_token, limit=page_limit(asked.limit), branch=asked.branch, version=asked.version)
    reads.refuse_a_branch_this_door_cannot_honour(asked.branch, door="list_table_indices")
    return cast("ListTableIndicesResponse", table.read_natively("list_table_indices", req))  # typed by the method's name


@spec_router.post("/{id}/index/{index_name}/stats", response_model_exclude_none=True)
def describe_table_index_stats(
    *,
    id: str,
    index_name: str,
    table: DoorTableDep,
    body: DescribeTableIndexStatsRequest | None = None,
) -> DescribeTableIndexStatsResponse:
    """The statistics of a named index on the table's main branch.

    A `branch` is refused with 406, and a body naming another index than the path with 400.
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    index_name = _index_named(index_name, body.index_name if body else None)
    branch = body.branch if body else None
    req = DescribeTableIndexStatsRequest(id=segments, index_name=index_name, branch=branch, version=body.version if body else None)
    reads.refuse_a_branch_this_door_cannot_honour(branch, door="describe_table_index_stats")
    return cast("DescribeTableIndexStatsResponse", table.read_natively("describe_table_index_stats", req))  # typed by the method's name


@spec_router.post("/{id}/index/{index_name}/drop", response_model_exclude_none=True)
async def drop_table_index(
    *,
    id: str,
    index_name: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
    body: DropTableIndexRequest | None = None,
    branch: Annotated[
        str | None,
        Query(description="Refused with 406: an index is dropped on the main branch only."),
    ] = None,
) -> DropTableIndexResponse:
    """Drop a named index from the table's main branch, which commits a new version.

    A `branch` in the query or the body is refused with 406 and nothing is dropped. A body naming another index than
    the path is refused with 400. A system index is refused with 406, and one the table does not hold with 404 (code
    6).
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    index_name = _index_named(index_name, body.index_name if body else None)
    if body is not None and "branch" in body.model_fields_set:
        branch = body.branch
    reads.refuse_a_branch_this_door_cannot_honour(branch, door="drop_table_index")
    response = await run_in_threadpool(partial(writes.drop_index, table, so, index_name, transaction_properties=lineage_deps.door_stamp(token, DROP_INDEX)))
    await lineage_deps.emit_measured_write(
        emitter,
        segments,
        table=table,
        so=so,
        token=token,
        operation=DROP_INDEX,
        uuids=uuids,
        pin_version=await run_in_threadpool(partial(versions.committed_version, table, so, response.transaction_id, branch=None)),
        branch=None,
    )
    return response
