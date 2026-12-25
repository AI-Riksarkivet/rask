"""How the catalog reads a request's path: from the bytes the client sent, with a bare `+` as a space.

pylance's REST client sends a space in a name as a bare `+` and a `+` as `%2B`, while the server decodes only percent
escapes. The bytes are intact only if no proxy rewrote the path (Traefik 3.7.8 turns `%2B` into `+` when it rewrites a
prefix), so the Gateway passes the public prefix (`LANCE_PUBLIC_PATH_PREFIX`) through and it is stripped here.
"""

import re
from typing import Final
from urllib.parse import unquote

from lance_namespace import InvalidInputError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from catalog.core.config import Settings
from lakehouse.problems.ns_errors import error_response


_ESCAPED_SLASH: Final = re.compile(rb"%2f", re.IGNORECASE)


class PathReadingMiddleware:
    """Strip the catalog's public prefix and one `/` at the end from the path, and read a bare `+` as a space.

    It wraps the whole app, so that every layer beneath decides on the same path. A path holding an escaped `/` is left as
    sent, for `EscapedSlashRefusal`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw = scope.get("raw_path") if scope["type"] == "http" else None
        if raw is None or _ESCAPED_SLASH.search(raw):
            await self._app(scope, receive, send)
            return
        bare = _without_prefix(raw, _public_prefix(scope))
        if bare != b"/":
            bare = bare.removesuffix(b"/")
        if bare != raw or b"+" in raw:
            scope = {**scope, "raw_path": bare, "path": unquote(bare.decode("ascii").replace("+", " "))}
        await self._app(scope, receive, send)


class EscapedSlashRefusal:
    """Refuse a path holding an escaped `/` with 400.

    Decoding it would split the name that holds it, and the caller would be told the route does not exist. It runs inside
    the request's span, so the refusal carries its trace.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw = scope.get("raw_path") if scope["type"] == "http" else None
        if raw is not None and _ESCAPED_SLASH.search(raw):
            await _escaped_slash_refusal()(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _public_prefix(scope: Scope) -> bytes:
    """The prefix the Gateway publishes the catalog under; empty until the lifespan has published the settings."""
    app = scope.get("app")
    settings = getattr(app.state, "settings", None) if app is not None else None
    return settings.public_path_prefix.encode("ascii") if isinstance(settings, Settings) else b""


def _without_prefix(raw: bytes, prefix: bytes) -> bytes:
    """`raw` with `prefix` stripped where whole segments match, else unchanged."""
    if prefix and (raw == prefix or raw.startswith(prefix + b"/")):
        return raw[len(prefix) :] or b"/"
    return raw


def _escaped_slash_refusal() -> JSONResponse:
    """The refusal, rendered here because the app's exception handlers run beneath this layer."""
    return error_response(InvalidInputError("a path segment holds '/', escaped as %2F: no name holds '/' (ADR 0173 §4), and no route carries one"))
