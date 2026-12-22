"""The materialized view endpoints. The `dir` backend stubs both operations, so each answers 406."""

from typing import cast

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    CreateMaterializedViewRequest,
    CreateMaterializedViewResponse,
    RefreshMaterializedViewRequest,
    RefreshMaterializedViewResponse,
)

from catalog.api.dependencies import DataNamespaceDep, NamespaceDep
from catalog.core import native
from catalog.core.identifiers import parse_identifier, reconcile_body_id


spec_router = APIRouter(prefix="/v1/materialized_view", tags=["materialized_view"])


@spec_router.post("/{id}/create", response_model_exclude_none=True, status_code=201)
async def create_materialized_view(
    id: str,
    body: CreateMaterializedViewRequest,
    ns: NamespaceDep,
) -> CreateMaterializedViewResponse:
    """Not supported (406): the catalog serves no materialized views."""
    # A backend that serves views needs an owner grant and a uuid written here for each view it creates.
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    answered = await run_in_threadpool(native.call, ns, "create_materialized_view", body)
    return cast("CreateMaterializedViewResponse", answered)  # typed by the method's name


@spec_router.post("/{id}/refresh", response_model_exclude_none=True, status_code=202)
def refresh_materialized_view(id: str, data_ns: DataNamespaceDep, body: RefreshMaterializedViewRequest | None = None) -> RefreshMaterializedViewResponse:
    """Not supported (406): the catalog serves no materialized views."""
    req = body or RefreshMaterializedViewRequest()
    req.id = reconcile_body_id(parse_identifier(id), req.id)
    return cast("RefreshMaterializedViewResponse", native.call(data_ns, "refresh_materialized_view", req))  # typed by the method's name
