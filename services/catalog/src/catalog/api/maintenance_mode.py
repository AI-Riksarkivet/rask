"""The read-only window: while `LANCE_MAINTENANCE_READ_ONLY` is set, every request that writes is answered 503.

Reads and the health endpoints go on. The catalog's timers stop too (`catalog.api.timers`).
"""

import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.routing import iter_route_contexts
from lance_namespace import ErrorCode, InternalError
from starlette.routing import Match

from catalog.api.dependencies import app_wire
from catalog.api.read_actions import READ_ACTIONS, TABLE_VEND_ROUTE
from catalog.api.route_path import route_path
from catalog.core import vending
from catalog.core.config import Settings
from lakehouse.problems.envelope import problem_response
from lakehouse.problems.ns_errors import error_response


RETRY_AFTER_SECONDS = 60
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

log = logging.getLogger(__name__)

#: Every path prefix the catalog serves endpoints under. One left out would accept writes during a window.
GATED_MOUNTS: tuple[str, ...] = ("/v1/", "/management/v1/")


def is_mutating(request: Request) -> bool:
    """Whether `request` writes, or cannot be told to only read.

    A `POST` reads only where the route it matches ends in one of `READ_ACTIONS`, or gives out a read credential. The
    route is asked and not the path, whose last part may be a name the caller chose: a project may be called `list`.
    """
    method = request.method.upper()
    if method in _SAFE_METHODS:
        return False
    if method != "POST":
        return True
    template = _matched_route(request)
    if template is None:
        return True
    if template == TABLE_VEND_ROUTE:
        return vending.requested_tier(request.query_params) != "read"
    return template.rsplit("/", 1)[-1] not in READ_ACTIONS


def _matched_route(request: Request) -> str | None:
    """The path template of the route the router would pick for `request`, or `None` when it matches none.

    `app.routes` alone would not do: this FastAPI holds an included router there as one route that hides those inside it.
    """
    for route in iter_route_contexts(request.app.routes):
        match, _ = route.matches(request.scope)
        if match == Match.FULL:
            return route.path_format
    return None


def maintenance_response() -> JSONResponse:
    """The 503 for a write during the window; built here because a raised error cannot carry its `Retry-After`."""
    return problem_response(
        ErrorCode.SERVICE_UNAVAILABLE,
        status=503,
        title="MaintenanceMode",
        slug="maintenance",
        detail="Catalog is in read-only maintenance mode; retry after the window.",
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def maintenance_refusal(request: Request) -> JSONResponse | None:
    """The answer to a write during the window, or `None` to let the request through.

    Where the app holds no settings, nothing can say whether a window is open, so a write is refused as a server fault.
    """
    try:
        read_only, fault = app_wire(request, "settings", Settings).maintenance_read_only, None
    except InternalError as exc:
        read_only, fault = True, exc
    if not read_only:
        return None
    # `request.url.path` would cut the path at a `?` in a name.
    path = route_path(request.scope)
    if path.startswith(GATED_MOUNTS) and is_mutating(request):
        return fault_response(fault) if fault is not None else maintenance_response()
    return None


def fault_response(fault: InternalError) -> JSONResponse:
    """A middleware's answer to a server fault, its detail redacted: what a middleware raises reaches no error handler."""
    return error_response(fault)
