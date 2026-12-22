"""A refusal that an ASGI layer decides while the app reads the request's body.

Raising from the read is not enough: FastAPI (0.140.13) answers any exception from it with a 400 of its own. So the refusal
is sent from the read itself, what the app sends after it is dropped, and the exception that stops the app is swallowed.
"""

from collections.abc import Awaitable, Callable
from typing import NoReturn

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _ReadRefusedError(Exception):
    """Raised into the app from the read a layer refused, to stop it."""


class ReadRefusal:
    """One request's refusable read: run the app through `run`, and call `refuse` from the read."""

    def __init__(self, send: Send, answer: Callable[[Send], Awaitable[None]]) -> None:
        self._send = send
        self._answer = answer
        self._started = False
        self._refused = False

    async def refuse(self) -> NoReturn:
        """Send the refusal, unless the app has begun its answer, and stop the app's read.

        After an answer has begun nothing can be sent, so `run` raises and the server ends the connection.

        Raises:
            _ReadRefusedError: Always, into the app.
        """
        if not self._started:
            self._refused = True
            await self._answer(self._send)
        raise _ReadRefusedError

    async def run(self, app: ASGIApp, scope: Scope, receive: Receive) -> None:
        """Run `app` on the request, its body read through `receive`; what it sends after a refusal is dropped."""
        try:
            await app(scope, receive, self._sent)
        except* _ReadRefusedError:  # a `BaseHTTPMiddleware` hands it back in a group
            # One that is another layer's, or that sent no answer, goes on up.
            if not self._refused:
                raise

    async def _sent(self, message: Message) -> None:
        if self._refused:
            return
        self._started = self._started or message["type"] == "http.response.start"
        await self._send(message)


__all__ = ["ReadRefusal"]
