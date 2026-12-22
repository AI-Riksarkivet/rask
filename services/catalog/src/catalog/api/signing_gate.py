"""Refuses every write while the catalog has no key to sign its announcement with, or none to derive its run id from.

Such a write would be committed and nobody would hear of it. The keys are read again in the background, so the refusal
ends by itself.
"""

from typing import cast

from fastapi import Request
from fastapi.responses import JSONResponse
from lance_namespace import ErrorCode, InternalError

from catalog.api.dependencies import app_wire
from catalog.api.maintenance_mode import GATED_MOUNTS, fault_response, is_mutating
from catalog.api.route_path import route_path
from catalog.core.commit_ids import STATE as COMMIT_IDS_STATE
from catalog.core.commit_ids import CommitIds
from lakehouse.governed.signing_key import SIGNING_STATE, SigningKeyHolder
from lakehouse.problems.envelope import problem_response
from lakehouse.process.probes import ReadyCheck
from lakehouse.schemas.health import Readiness, ReadinessStatus


#: How often `lakehouse.governed.signing_key` reads a missing key again.
RETRY_AFTER_SECONDS = 15


def unsigned_response() -> JSONResponse:
    """The 503 for a refused write. It does not say why the key is missing: only the readiness check may tell."""
    return problem_response(
        ErrorCode.SERVICE_UNAVAILABLE,
        status=503,
        title="SigningUnavailable",
        slug="signing",
        detail="The catalog cannot sign the announcement this write would make; retry once its signing key is back.",
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def commit_ids_of(request: Request) -> CommitIds:
    """The holder of the key that commits' run ids are derived from.

    There is no fallback to an empty key, under which any producer could compute the run ids.

    Raises:
        InternalError: The app was started without a holder.
    """
    # `CommitIds` is a union of two classes, which `app_wire` cannot take as a type; it does not check the type anyway.
    return cast("CommitIds", app_wire(request, COMMIT_IDS_STATE, object))


def _unready(request: Request) -> bool:
    """Whether either key is missing now. A signing holder of `None` means this deployment does not sign.

    Raises:
        InternalError: The app was started without one of the two holders.
    """
    holder = app_wire(request, SIGNING_STATE, SigningKeyHolder, none_is_off=True)
    return (holder is not None and not holder.ready) or not commit_ids_of(request).ready


def unsigned_refusal(request: Request) -> JSONResponse | None:
    """The answer to a write while a key is missing, or `None` to let the request through.

    Where the app was started without a holder, a write is answered 500 and not told to retry, since waiting would not help.
    """
    try:
        unready, fault = _unready(request), None
    except InternalError as exc:
        unready, fault = True, exc
    # `request.url.path` would cut the path at a `?` in a name.
    path = route_path(request.scope)
    if not (unready and path.startswith(GATED_MOUNTS) and is_mutating(request)):
        return None
    return fault_response(fault) if fault is not None else unsigned_response()


def commit_ids_ready_check(inner: ReadyCheck) -> ReadyCheck:
    """Extend the `/readyz` check `inner`: a catalog without its commit id key is `unhealthy`, and says why."""

    async def check(request: Request) -> Readiness:
        body = await inner(request)
        holder = commit_ids_of(request)
        if holder.ready:
            return body
        return body.model_copy(update={"status": ReadinessStatus.unhealthy, "components": {**body.components, "commit_ids": holder.reason}})

    return check
