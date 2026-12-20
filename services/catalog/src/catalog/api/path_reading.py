"""How the catalog reads a request's path: as its client spelled it, a bare `+` as a space, and an escaped `/` naming
nothing ([[LH-526]]).

pylance's Rust `RestNamespace` sends a space in an identifier as a bare `+` and a `+` as `%2B` (measured, ADR 0173),
while the server decodes only percent-escapes into the path it routes on, so a name holding a space would reach its door
spelled with a `+`. The catalog reads its path from the bytes the client sent (`raw_path`), decoded as uvicorn decodes
them but with a bare `+` read as the space it stands for. A `%2B` stays a `+`, which no name holds (ADR 0173 §4), so a
naming door refuses it rather than read a name the client never sent. A client escaping a space as `%20`, as the spec's
generated urllib3 client does, reads the same either way.

A `/` escaped as `%2F` is decoded before routing and splits the segment holding it, so no route can carry one, and an
identifier holding one would answer as a route that does not exist. No name holds a `/`, so a path spelling one is
refused here, as the spec's malformed request.

Those bytes reach the catalog only where nothing between rebuilt the path. The platform's Gateway therefore publishes the
catalog under its public prefix (`LANCE_PUBLIC_PATH_PREFIX`) without rewriting it, and the catalog strips the prefix here
from the bytes as sent: a route rewriting the prefix rebuilds the path from its decoded form, so `%2B` and `%2F` arrive
as `+` and `/` (measured on Traefik 3.7.8). A path without the prefix, an in-cluster caller's, is read as it is.

Two pure-ASGI layers. :class:`PathReadingMiddleware` wraps the app's entry point (the factory's ``entry_middleware``),
outside the request's server span, so the span is named by the route the request reached and every layer beneath reads
the one path: the write shed, the body cap, the gates that classify a write by its path, routing and the doors.
:class:`EscapedSlashRefusal` answers inside the span, so its refusal carries the request's trace like every other.
"""

import re
from typing import Final
from urllib.parse import unquote

from lance_namespace import InvalidInputError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from catalog.core.config import Settings
from lakehouse.problems.ns_errors import error_response


#: `/` escaped, in either case.
_ESCAPED_SLASH: Final = re.compile(rb"%2f", re.IGNORECASE)


class PathReadingMiddleware:
    """Read a request's path from the bytes its client sent: strip the catalog's public prefix and read a bare ``+`` as a
    space. A path holding an escaped ``/`` is left as sent, for :class:`EscapedSlashRefusal`."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw = scope.get("raw_path") if scope["type"] == "http" else None
        if raw is None or _ESCAPED_SLASH.search(raw):
            await self._app(scope, receive, send)
            return
        unprefixed = _without_prefix(raw, _public_prefix(scope))
        if unprefixed != raw or b"+" in raw:
            scope = {**scope, "raw_path": unprefixed, "path": unquote(unprefixed.decode("ascii").replace("+", " "))}
        await self._app(scope, receive, send)


class EscapedSlashRefusal:
    """Refuse a path holding an escaped ``/`` with the spec's 400."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw = scope.get("raw_path") if scope["type"] == "http" else None
        if raw is not None and _ESCAPED_SLASH.search(raw):
            await _escaped_slash_refusal()(scope, receive, send)
            return
        await self._app(scope, receive, send)


def _public_prefix(scope: Scope) -> bytes:
    """The prefix the Gateway publishes the catalog under, as the settings the lifespan published name it; empty before
    the lifespan has published any."""
    app = scope.get("app")
    settings: Settings | None = getattr(app.state, "settings", None) if app is not None else None
    return settings.public_path_prefix.encode("ascii") if settings is not None else b""


def _without_prefix(raw: bytes, prefix: bytes) -> bytes:
    """``raw`` with ``prefix`` stripped where it begins the path at a segment boundary, else ``raw`` unchanged."""
    if prefix and (raw == prefix or raw.startswith(prefix + b"/")):
        return raw[len(prefix) :] or b"/"
    return raw


def _escaped_slash_refusal() -> JSONResponse:
    """The spec's InvalidInput for a path holding ``%2F``, rendered here: this layer answers before the app's handlers."""
    return error_response(InvalidInputError("a path segment holds '/', escaped as %2F: no name holds '/' (ADR 0173 §4), and no route carries one"))
