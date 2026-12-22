"""Answers a request that failed because the object store was out or full, and raises nothing on.

An exception handler for `Exception` could answer it too, but Starlette (1.10.0) raises the exception again after such a
handler, and the server would log each outage as a crash.
"""

import logging

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lakehouse.problems.ns_errors import store_full, store_unavailable
from lakehouse.storage.outage import reads_as_store_full, reads_as_store_outage


class StoreOutageMiddleware:
    """Answer 503 for a store that did not answer and 507 for a write it refused at its quota, each logged once.

    Any other failure is raised on, and so is one met after the answer has begun.
    """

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
        except Exception as exc:
            if started:
                raise
            if reads_as_store_outage(exc):
                answer = store_unavailable(exc, scope, log=self._log)
            elif reads_as_store_full(exc):
                answer = store_full(exc, scope, log=self._log)
            else:
                raise
            await answer(scope, receive, send)
