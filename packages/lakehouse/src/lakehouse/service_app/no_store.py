"""Keeps every answer out of caches, unless its door names its own caching.

A door may answer storage credentials, and HTTP lets a cache keep an answer that says nothing of caching and serve it to the
next caller. Every answer is covered, so that a door added later needs nothing to be safe.
"""

from typing import Final

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_NO_STORE: Final = "no-store"
_VARIES_ON: Final = "Authorization"


class NoStoreMiddleware:
    """Set `Cache-Control: no-store` on an answer that has no `Cache-Control`, and vary every answer on `Authorization`."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def uncached(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("Cache-Control", _NO_STORE)
                # An answer passed on from another process varies on it already.
                if _VARIES_ON.lower() not in {name.strip().lower() for value in headers.getlist("Vary") for name in value.split(",")}:
                    headers.add_vary_header(_VARIES_ON)
            await send(message)

        await self._app(scope, receive, uncached)


__all__ = ["NoStoreMiddleware"]
