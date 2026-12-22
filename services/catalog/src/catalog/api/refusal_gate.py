"""A middleware that answers a request its `Refuser` refuses, before the route runs and before the body is read.

It is pure ASGI because Starlette's `BaseHTTPMiddleware` would pass every Arrow stream through a memory stream and a
task group.
"""

from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send


#: Decides from a request's head alone: the answer to send instead of its route's, or `None` to let it through.
type Refuser = Callable[[Request], Response | None]


class RefusalGate:
    """Sends the refusal `refuser` returns; passes every other request, and every scope that is not HTTP, to `app`."""

    def __init__(self, app: ASGIApp, *, refuser: Refuser) -> None:
        self._app = app
        self._refuser = refuser

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        answer = self._refuser(Request(scope)) if scope["type"] == "http" else None
        if answer is None:
            await self._app(scope, receive, send)
            return
        await answer(scope, receive, send)
