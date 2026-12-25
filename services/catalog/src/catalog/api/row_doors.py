"""The doors that read or rewrite a table's rows, and the layer that passes their requests on whole to the rows pods.

One heavy request can fill a process, so a catalog that is told an address (`LANCE_ROWS_ADDRESS`) runs none of these doors
itself (ADR 0239). The rows pods authenticate, authorize, commit and audit the request, so nothing here vouches for the caller.
"""

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from enum import StrEnum
from typing import Final, cast

import aiohttp
from fastapi import FastAPI
from fastapi.routing import RouteContext, iter_route_contexts
from lance_namespace import InvalidInputError, LanceNamespaceError, ServiceUnavailableError
from multidict import CIMultiDict
from opentelemetry import propagate
from starlette.datastructures import QueryParams
from starlette.routing import Match
from starlette.types import ASGIApp, Receive, Scope, Send
from yarl import URL

from catalog.api.v1.endpoints import columns, data, erasure, indices
from catalog.api.v1.router import api_router
from catalog.core.config import Settings
from catalog.core.modes import CreateMode
from catalog.services.idempotency_records import LEASE
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError, error_response
from lakehouse.process.health import Dependency


__all__ = ["RowDoors", "RowsUnavailableError", "open_rows", "rows_dependency"]


log = logging.getLogger(__name__)

type _RawHeaders = list[tuple[bytes, bytes]]


class _Kind(StrEnum):
    """What a door does, which decides what its caller is told when the answer is lost."""

    reads = "reads"
    #: It writes, and applies a request sent again under its `Idempotency-Key` once.
    writes_once = "writes_once"
    writes = "writes"


_DOORS: Final[frozendict[Callable[..., object], _Kind]] = frozendict(
    {
        data.query_table: _Kind.reads,
        data.count_table_rows: _Kind.reads,
        data.explain_table_query_plan: _Kind.reads,
        data.analyze_table_query_plan: _Kind.reads,
        data.read_table_changes: _Kind.reads,
        data.read_table_blob: _Kind.reads,
        indices.describe_table_index_stats: _Kind.reads,
        data.create_table: _Kind.writes_once,
        data.insert_into_table: _Kind.writes_once,
        data.merge_insert_into_table: _Kind.writes_once,
        data.update_table: _Kind.writes_once,
        data.delete_from_table: _Kind.writes_once,
        columns.alter_table_add_columns: _Kind.writes,
        columns.alter_table_alter_columns: _Kind.writes,
        erasure.erase_subject: _Kind.writes,
        # It deletes the versions that still hold the subject, so it is no read.
        erasure.verify_erasure: _Kind.writes,
    }
)


def _mounted() -> list[tuple[RouteContext, _Kind]]:
    """The route of each door with its kind.

    Raises:
        ValueError: A door is not served, so its requests would never be passed on.
    """
    routes = {getattr(route.original_route, "endpoint", None): route for route in iter_route_contexts(api_router.routes)}
    if missing := _DOORS.keys() - routes.keys():
        raise ValueError(f"row doors that no route serves: {missing}")
    return [(routes[door], kind) for door, kind in _DOORS.items()]


_ROUTES: Final = _mounted()

#: Where the lifespan keeps the connection to the rows pods; `None` in a process that serves the row doors itself.
_STATE: Final = "rows"

_CONNECT_SECONDS: Final = 2.0
#: How much longer than the rows pods' own deadline their answer is waited for, so that the deadline's answer arrives.
_PAST_THE_DEADLINE_SECONDS: Final = 5.0

_LENGTHS: Final = frozenset({b"content-length", b"transfer-encoding"})
#: Headers of one connection alone (RFC 9110 § 7.6.1).
_HOP_BY_HOP: Final = frozenset({b"connection", b"keep-alive", b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade"})
#: uvicorn writes both on every answer, so the rows pods' would be second copies.
_THE_SERVERS_OWN: Final = frozenset({b"date", b"server"})
#: Characters aiohttp (3.14.5) refuses in a header value, with an error that would read as a fault of the catalog.
_CONTROL: Final = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


class RowsUnavailableError(ServiceUnavailableError):
    """The rows pods did not answer, and the request may be sent again."""


class Rows:
    """The connection to the rows pods at `address`, a new one for each request, so that their Service spreads the requests."""

    def __init__(self, address: str, *, deadline_seconds: float) -> None:
        self._address = address
        self.answer_seconds: Final = deadline_seconds + _PAST_THE_DEADLINE_SECONDS
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, force_close=True),
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=None, connect=_CONNECT_SECONDS, sock_read=self.answer_seconds),
            skip_auto_headers=("User-Agent", "Accept", "Accept-Encoding", "Content-Type"),
        )

    async def close(self) -> None:
        await self._session.close()

    async def ask(self, method: str, target: str, *, headers: CIMultiDict[str], body: AsyncGenerator[bytes] | None) -> aiohttp.ClientResponse:
        """Send a request and return its answer once that has begun. A redirect is answered as it is."""
        url = URL(f"http://{self._address}{target}", encoded=True)
        return await self._session.request(method, url, headers=headers, data=body, allow_redirects=False)

    async def answering(self) -> None:
        """Raise unless a rows pod says that it is ready."""
        async with self._session.get(f"http://{self._address}/readyz") as answer:
            answer.raise_for_status()


def open_rows(app: FastAPI, settings: Settings, *, stack: AsyncExitStack) -> Rows | None:
    """Attach the connection to the rows pods to `app`, closed by `stack`; `None` when the settings name no address."""
    rows = Rows(settings.rows_address, deadline_seconds=settings.request_deadline_seconds) if settings.rows_address else None
    if rows is not None:
        stack.push_async_callback(rows.close)
    setattr(app.state, _STATE, rows)
    return rows


def rows_dependency(rows: Rows | None) -> list[Dependency]:
    """The rows pods as a health dependency, reported and never required: every other door serves without them."""
    return [Dependency(name="rows", read=rows.answering, required=False)] if rows is not None else []


class RowDoors:
    """Pass a row door's request on to the rows pods where the app has their address; send any other to `app`."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette's state is untyped, and an app whose lifespan has not run has none.
        rows = cast("Rows | None", getattr(scope["app"].state, _STATE, None)) if scope["type"] == "http" else None
        found = _door_of(scope) if rows is not None else None
        # The app itself refuses a body given two lengths; passed on, it would arrive with one of them.
        if rows is None or found is None or {name for name, _ in scope["headers"]} >= _LENGTHS:
            await self._app(scope, receive, send)
            return
        route, kind = found
        await _Passage(scope, receive, send, rows=rows, route=route, kind=kind).run()


def _door_of(scope: Scope) -> tuple[str, _Kind] | None:
    """The path template and the kind of the row door that `scope` asks for. Another method on its path asks for none."""
    found = next(((route, kind) for route, kind in _ROUTES if route.matches(scope)[0] == Match.FULL), None)
    if found is None:
        return None
    route, kind = found
    if getattr(route.original_route, "endpoint", None) is data.create_table and _overwrites(scope):
        # An overwrite's key is refused for good once its first attempt is lost.
        kind = _Kind.writes
    return route.path_format or "", kind


def _overwrites(scope: Scope) -> bool:
    """Whether a create asks to replace the table. The door refuses a mode it does not know, and writes nothing."""
    try:
        return CreateMode.parse(QueryParams(scope["query_string"]).get("mode")) is CreateMode.OVERWRITE
    except InvalidInputError:
        return False


class _CallerGoneError(Exception):
    """The caller went away while it was sending its body."""


class _Passage:
    """One request on its way to the rows pods, and its answer on the way back."""

    def __init__(self, scope: Scope, receive: Receive, send: Send, *, rows: Rows, route: str, kind: _Kind) -> None:
        self._rows = rows
        self._scope = scope
        self._receive = receive
        self._send = send
        self._route = route
        self._kind = kind
        self._sends_a_body = any(name in _LENGTHS for name, _ in scope["headers"])
        self._sends_a_key = False
        self._body_taken = asyncio.Event()
        self._caller_gone = False
        self._answer_begun = False

    async def run(self) -> None:
        """Pass the request on, and stop when the caller goes away: the rows pod then hears of it as a caller's own leaving."""
        if not self._sends_a_body:
            self._body_taken.set()
        answering = asyncio.create_task(self._pass_on())
        leaving = asyncio.create_task(self._until_the_caller_leaves())
        try:
            await asyncio.wait({answering, leaving}, return_when=asyncio.FIRST_COMPLETED)
            if answering.done():
                await answering
        finally:
            for task in (answering, leaving):
                task.cancel()
            await asyncio.gather(answering, leaving, return_exceptions=True)

    async def _pass_on(self) -> None:
        try:
            headers = _sendable(self._scope["headers"])
        except InvalidInputError as exc:
            await self._refuse(exc)
            return
        # The connection may have named the key as its own, and the rows pods then never see it.
        self._sends_a_key = "Idempotency-Key" in headers
        # So that the rows pod's records join this request's trace. The aiohttp instrumentation (0.66b2) writes the header
        # too, but only in a process that `opentelemetry-instrument` launched.
        propagate.inject(headers)
        query = self._scope["query_string"]
        # uvicorn takes a raw `#` for a part of the path or the query, and a URL ends at one.
        target = (self._scope["raw_path"] + (b"?" + query if query else b"")).replace(b"#", b"%23").decode("ascii")
        try:
            # aiohttp's own read timeout starts only once the body is sent, so a pod that hangs before that would hold the caller.
            async with asyncio.timeout(self._rows.answer_seconds):
                answer = await self._rows.ask(self._scope["method"], target, headers=headers, body=self._body() if self._sends_a_body else None)
            try:
                await self._pass_back(answer)
            finally:
                answer.close()
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as exc:
            await self._lost(exc, reached=False)
        except (aiohttp.ClientError, TimeoutError) as exc:
            if not self._caller_gone:
                await self._lost(exc, reached=True)

    async def _body(self) -> AsyncGenerator[bytes]:
        """The caller's body as it arrives."""
        # aiohttp (3.14.5) holds the headers back until the body's first piece, and the rows pod refuses many a request by them.
        yield b""
        while not self._body_taken.is_set():
            message = await self._receive()
            if message["type"] == "http.disconnect":
                self._caller_gone = True
                raise _CallerGoneError
            if not message.get("more_body", False):
                # Before the last piece is sent, since from then on the rows pod may have it all.
                self._body_taken.set()
            piece: object = message.get("body")
            if isinstance(piece, bytes) and piece:
                yield piece

    async def _until_the_caller_leaves(self) -> None:
        await self._body_taken.wait()
        while (await self._receive())["type"] != "http.disconnect":
            pass

    async def _pass_back(self, answer: aiohttp.ClientResponse) -> None:
        headers = _end_to_end(list(answer.raw_headers), but=_THE_SERVERS_OWN)
        await self._send({"type": "http.response.start", "status": answer.status, "headers": headers})
        self._answer_begun = True
        async for piece in answer.content.iter_any():
            await self._send({"type": "http.response.body", "body": piece, "more_body": True})
        await self._send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _lost(self, exc: Exception, *, reached: bool) -> None:
        """Log a lost answer and tell the caller what it may do. An answer that has begun can only end with its connection."""
        # The error's own text is left out, since aiohttp puts the URL in it, and the URL holds the caller's names.
        extra = {"method": self._scope["method"], "route": self._route, "answer_begun": self._answer_begun, "error_type": type(exc).__name__}
        log.warning("rows_answer_lost", extra=extra)
        if self._answer_begun:
            return
        unavailable = RowsUnavailableError("the rows pods did not answer, and the request may be sent again")
        # A door claims its key, and writes, only once it has the whole body.
        if self._kind is _Kind.reads or not (reached and self._body_taken.is_set()):
            await self._refuse(unavailable)
        elif self._kind is _Kind.writes_once and self._sends_a_key:
            # A pod that was killed leaves its claim on the key, and a resend is refused until the claim lapses.
            await self._refuse(unavailable, retry_after=LEASE)
        else:
            await self._refuse(CommitOutcomeUnknownError("the rows pods did not answer a write they had taken whole, so it may have applied"))

    async def _refuse(self, exc: LanceNamespaceError, *, retry_after: timedelta | None = None) -> None:
        """Answer `exc`, with `retry_after` in place of the wait its status is answered with."""
        answer = error_response(exc)
        if retry_after is not None:
            answer.headers["Retry-After"] = str(int(retry_after.total_seconds()))
        await answer(self._scope, self._receive, self._send)


def _end_to_end(headers: _RawHeaders, *, but: frozenset[bytes] = frozenset()) -> _RawHeaders:
    """`headers` without those of one connection, the ones its `Connection` names among them, and without `but`."""
    named = {option.strip().lower() for name, value in headers if name.lower() == b"connection" for option in value.split(b",")}
    return [(name, value) for name, value in headers if name.lower() not in _HOP_BY_HOP | named | but]


def _sendable(headers: _RawHeaders) -> CIMultiDict[str]:
    """The request's headers as aiohttp sends them.

    Raises:
        InvalidInputError: A value is not UTF-8, which aiohttp (3.14.5) would send as an empty one, or holds a control
            character.
    """
    sent: CIMultiDict[str] = CIMultiDict()
    for name, value in _end_to_end(headers):
        text = None
        with suppress(UnicodeDecodeError):
            text = value.decode("utf-8")
        if text is None or _CONTROL.search(text):
            raise InvalidInputError(f"the value of the header {name.decode('latin-1')!r} is not plain UTF-8 text")
        sent.add(name.decode("latin-1"), text)
    return sent
