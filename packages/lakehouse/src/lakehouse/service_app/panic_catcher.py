"""Answers a native library's panic inside a request with a problem body, and lets the process serve on (ADR 0203).

A panic from Lance or Arrow is a BaseException, so no exception handler of the app catches it.
"""

import logging

from lance_namespace import ErrorCode
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lakehouse.problems.envelope import send_problem
from lakehouse.process.supervision import is_panic


class PanicCatcherMiddleware:
    """Answer a panic that escapes the app with a 500 problem body, logged under `log`."""

    def __init__(self, app: ASGIApp, *, log: logging.Logger) -> None:
        self._app = app
        self._log = log

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = False

        async def tracked(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, receive, tracked)
        except BaseException as exc:
            if not is_panic(exc):
                raise
            self._log.error("request_panicked", exc_info=exc, extra={"method": scope.get("method"), "path": scope.get("path")})
            if started:
                raise  # half an answer is sent, so the server can only close the connection
            await _answer(send)


async def _answer(send: Send) -> None:
    await send_problem(
        send,
        ErrorCode.INTERNAL,
        status=500,
        title="Internal Server Error",
        slug="internal-error",
        detail="the request failed inside a native library; nothing it changed is known, so read what it changes before retrying it",
    )


__all__ = ["PanicCatcherMiddleware"]
