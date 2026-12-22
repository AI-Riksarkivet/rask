"""A request's caller is judged from its headers before FastAPI reads its body (ADR 0203).

FastAPI reads a route's body before it solves the route's dependencies (fastapi 0.165.0, `routing.get_request_handler`),
so a door that checked its bearer only in a dependency would buffer the whole body of a caller with no token.
`judge_before_the_body` runs the service's judge first on every route that depends on its authentication gate.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Final, cast

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, SkipValidation
from starlette.types import Receive, Scope, Send

from lakehouse.governed.door_caller import caller_of
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.machine_identity import ServicePrincipal
from lakehouse.governed.settings import OidcSettings


#: Judges a request from its headers alone: it raises the gate's own refusal, or returns having kept the caller.
type Judge = Callable[[Request], Awaitable[None]]

#: A verified caller: a person, or a machine (a cluster service or an identity provider's client). `.subject` is the
#: principal key authorization checks, and `isinstance(caller, ServicePrincipal)` is the one test for a machine.
type Caller = PersonPrincipal | ServicePrincipal

#: The `request.state` attribute a judge keeps the caller it admitted in.
_ADMITTED: Final = "admitted_caller"
#: `auto_error=False`: the door raises `UnauthenticatedError` itself, so a 401 is problem+json.
_BEARER: Final = HTTPBearer(auto_error=False, description="OIDC bearer token")
type _Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)]


def _bearer_of(credentials: HTTPAuthorizationCredentials | None) -> str | None:
    """The bearer a request presented; `HTTPBearer` answers none for a header with no scheme or no credential."""
    return credentials.credentials if credentials is not None else None


class DoorGate(BaseModel):
    """The authentication gate a service's governed doors depend on, and the judge that runs before a body is read."""

    # The two are functions FastAPI resolves, which pydantic cannot validate.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    authenticate: SkipValidation[Callable[..., Caller | None]]
    judge: SkipValidation[Judge]


def door_gate(settings: Callable[[], OidcSettings | Awaitable[OidcSettings]]) -> DoorGate:
    """The gate of a service whose settings dependency is `settings`.

    With OIDC off it admits everyone as `None`. With OIDC on it answers the caller the bearer proves, or raises as
    `door_caller.caller_of` does. The gate is a plain `def` because verifying a bearer may fetch the issuer's keys, and
    FastAPI then runs it off the event loop.
    """

    def authenticate(request: Request, resolved: Annotated[OidcSettings, Depends(settings)], credentials: _Credentials) -> Caller | None:
        """The caller the judge admitted before the body was read; otherwise judged here."""
        judged, caller = admitted_caller(request)
        if judged:
            return caller
        return caller_of(request.app.state, resolved, _bearer_of(credentials))

    return DoorGate(authenticate=authenticate, judge=caller_judge(gate=authenticate, settings=settings))


def caller_judge(*, gate: Callable[..., object], settings: Callable[[], OidcSettings | Awaitable[OidcSettings]]) -> Judge:
    """The judge for a service whose doors depend on `gate`: it verifies the bearer and keeps the caller for the gate.

    It runs outside FastAPI's dependency resolution, so it applies the app's `dependency_overrides` itself: an override of
    `settings` is used, and with an override of `gate` it leaves the judging to that gate. `settings` is the dependency
    the gate declares, and it or its override may be sync or async.
    """

    async def judge(request: Request) -> None:
        overrides = request.app.dependency_overrides
        if gate in overrides:
            return
        provided = overrides.get(settings, settings)()
        resolved = await provided if isinstance(provided, Awaitable) else provided
        if not resolved.oidc_enabled:
            return
        bearer = _bearer_of(await _BEARER(request))
        setattr(request.state, _ADMITTED, await run_in_threadpool(caller_of, request.app.state, resolved, bearer))

    return judge


def admitted_caller(request: Request) -> tuple[bool, Caller | None]:
    """Whether a judge admitted the request's caller before its body was read, and the caller it kept."""
    caller = cast("Caller | None", getattr(request.state, _ADMITTED, None))  # Starlette types no state attribute
    return hasattr(request.state, _ADMITTED), caller


def judge_before_the_body(app: FastAPI, *, gate: Callable[..., object], judge: Judge) -> int:
    """Make every route of `app` that depends on `gate`, directly or not, run `judge` before FastAPI reads the body.

    Call it once every such route is mounted: a route added later is not covered. Calling it again changes nothing for a
    route already judged.

    Returns:
        How many routes judge first.
    """
    gated: list[APIRoute] = []
    # `app.router.routes` holds an included router as one opaque entry (fastapi 0.165.0), so its routes are walked here.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if isinstance(route, APIRoute) and route not in gated and _depends_on(context.dependant, gate):
            gated.append(route)
    for route in gated:
        # Routers are module objects, so an app built twice mounts the same routes: a second wrap would judge twice.
        if not isinstance(route.handle, _JudgedHandle):
            # The router calls `handle` for its own routes and for included ones; `route.app` never runs for the latter.
            setattr(route, "handle", _JudgedHandle(route, judge))  # noqa: B010 — the type checker refuses an assignment to a method by name
    return len(gated)


def _depends_on(dependant: Dependant, gate: Callable[..., object]) -> bool:
    return any(sub.call is gate or _depends_on(sub, gate) for sub in dependant.dependencies)


class _JudgedHandle:
    """A route's `handle` that runs `judge` first.

    A request of a method the route does not serve is handled unjudged, so it is still answered 405.
    """

    def __init__(self, route: APIRoute, judge: Judge) -> None:
        self._methods = route.methods
        self._handle = route.handle
        self._judge = judge

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._methods or scope["method"] in self._methods:
            await self._judge(Request(scope, receive))
        await self._handle(scope, receive, send)


__all__ = ["Caller", "DoorGate", "Judge", "admitted_caller", "caller_judge", "door_gate", "judge_before_the_body"]
