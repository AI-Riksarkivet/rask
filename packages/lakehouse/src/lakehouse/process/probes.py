"""The router every lakehouse process serves `/livez` and `/readyz` with."""

from collections.abc import Awaitable, Callable
from http import HTTPStatus

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from lakehouse.process.lifecycle import is_draining, is_started
from lakehouse.schemas.health import Liveness, LivenessStatus, Readiness, ReadinessStatus


#: A service's own readiness check, asked only while the process is started and not draining. It must answer from what the
#: process holds and await nothing of the serving loop's: the probes may run on another loop.
type ReadyCheck = Callable[[Request], Awaitable[Readiness]]
#: The answers that keep a pod in its Service.
_IN_ROTATION = frozenset({ReadinessStatus.ready, ReadinessStatus.degraded})
#: Whether the process's own work still turns, for one whose probes run on another loop. It must not wait or touch a
#: dependency.
type LiveCheck = Callable[[], bool]


def _serve(body: Readiness) -> JSONResponse:
    status = HTTPStatus.OK if body.status in _IN_ROTATION else HTTPStatus.SERVICE_UNAVAILABLE
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


def make_probes_router(ready_check: ReadyCheck, live_check: LiveCheck | None = None) -> APIRouter:
    """The probe router. Without a `live_check`, `/livez` proves only that the loop serving it turns."""
    probes = APIRouter(tags=["health"])

    # Both are `async def`: a sync one would queue for a request thread and fail when the pod is busiest.
    @probes.get("/livez", response_model=Liveness, responses={HTTPStatus.SERVICE_UNAVAILABLE: {"model": Liveness}})
    async def livez() -> JSONResponse:
        if live_check is None or live_check():
            return JSONResponse(status_code=HTTPStatus.OK, content=Liveness().model_dump(mode="json"))
        return JSONResponse(status_code=HTTPStatus.SERVICE_UNAVAILABLE, content=Liveness(status=LivenessStatus.stalled).model_dump(mode="json"))

    @probes.get("/readyz", response_model=Readiness, responses={HTTPStatus.SERVICE_UNAVAILABLE: {"model": Readiness}})
    async def readyz(request: Request) -> JSONResponse:
        state = request.app.state
        # Draining first, so the check never touches a dependency that is already closing.
        if is_draining(state):
            return _serve(Readiness(status=ReadinessStatus.shutting_down))
        if not is_started(state):
            return _serve(Readiness(status=ReadinessStatus.starting))
        return _serve(await ready_check(request))

    return probes


__all__ = ["LiveCheck", "ReadyCheck", "make_probes_router"]
