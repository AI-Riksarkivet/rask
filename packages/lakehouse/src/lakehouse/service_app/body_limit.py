"""The largest body a request may send, refused 413 before it is buffered, and a body given two lengths, refused 400.

A door reads its whole body into memory, so without a limit one large request ends the process.
"""

from collections.abc import Callable

from lance_namespace import ErrorCode
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lakehouse.problems.envelope import send_problem
from lakehouse.service_app.read_refusal import ReadRefusal


class BulkBodies(BaseModel):
    """The routes of a service whose bodies are bulk, and the limit they are held to in place of the app's.

    Name only routes that do not parse JSON: a JSON body is parsed on the event loop, whatever its size.
    """

    model_config = ConfigDict(frozen=True)

    max_bytes: int = Field(ge=1)
    #: Whether the request `scope` is for one of those routes.
    matches: Callable[[Scope], bool]


class BodySizeLimitMiddleware:
    """Refuse a request whose body exceeds its route's limit: `max_bytes`, or `bulk`'s for a route it matches.

    A request with both Content-Length and Transfer-Encoding is refused too, and its connection closed.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int, bulk: BulkBodies | None = None) -> None:
        self._app = app
        self._max_bytes = max_bytes
        self._bulk = bulk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if "content-length" in headers and "transfer-encoding" in headers:
            await self._reject_two_lengths(send)
            return

        cap = self._bulk.max_bytes if self._bulk is not None and self._bulk.matches(scope) else self._max_bytes

        async def reject(send: Send) -> None:
            await self._reject(send, cap)

        # A declared length over the limit is refused before a byte is read.
        declared = headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > cap:
            await reject(send)
            return

        # A chunked body, or one longer than it declared, is refused in the read that passes the limit.
        refusal = ReadRefusal(send, reject)
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    await refusal.refuse()
            return message

        await refusal.run(self._app, scope, limited_receive)

    @staticmethod
    async def _reject_two_lengths(send: Send) -> None:
        # A server in front may have ended the request at the other length, so what follows on the connection is not read
        # as a request: RFC 9112 § 6.1 requires the close.
        await send_problem(
            send,
            ErrorCode.INVALID_INPUT,
            status=400,
            title="Bad Request",
            slug="bad-request",
            detail="the request gives its body two lengths, Content-Length and Transfer-Encoding; send one of them",
            headers=[(b"connection", b"close")],
        )

    @staticmethod
    async def _reject(send: Send, cap: int) -> None:
        await send_problem(
            send,
            ErrorCode.INVALID_INPUT,
            status=413,
            title="Payload Too Large",
            slug="payload-too-large",
            detail=(
                f"request body exceeds the {cap}-byte limit of this route; write large payloads "
                "directly to object storage with vended credentials instead of through the catalog"
            ),
        )


__all__ = ["BodySizeLimitMiddleware", "BulkBodies"]
