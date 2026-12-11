"""A gateway in front of a real upstream, under a real uvicorn, for a test whose claim is about what a proxy between a
client and its server does: it forwards each GET and POST as sent, and a test's hook may answer a request in its place
(a lost answer, an upstream that stopped answering) or note what it forwarded."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager

import httpx
from fastapi import FastAPI, Request, Response

from tests.live_server import serve


#: What a test does with a request before it is forwarded, given its method, path and body: the response to send in
#: the upstream's place, or ``None`` to forward it.
type BeforeForwarding = Callable[[str, str, bytes], Awaitable[Response | None]]
#: What a test does with the upstream's answer to a forwarded request, given its method, path and the answer: the
#: response to send in its place, or ``None`` to send the upstream's.
type AfterForwarding = Callable[[str, str, httpx.Response], Awaitable[Response | None]]


async def _forward_unchanged(_method: str, _path: str, _body: bytes) -> Response | None:
    return None


async def _answer_unchanged(_method: str, _path: str, _answered: httpx.Response) -> Response | None:
    return None


@contextmanager
def forwarding_gateway(upstream: str, *, before: BeforeForwarding = _forward_unchanged, after: AfterForwarding = _answer_unchanged) -> Generator[str]:
    """Serve a gateway in front of ``upstream``; yields its base URL. ``before`` and ``after`` are the test's hooks."""
    gateway = FastAPI()

    async def forwarded(request: Request, path: str) -> Response:
        body = await request.body()
        if (instead := await before(request.method, path, body)) is not None:
            return instead
        async with httpx.AsyncClient(timeout=10) as client:
            answered = await client.request(
                request.method,
                f"{upstream}/{path}",
                params=request.query_params,
                content=body,
                headers={"content-type": request.headers.get("content-type", "application/json")},
            )
        if (instead := await after(request.method, path, answered)) is not None:
            return instead
        return Response(answered.content, status_code=answered.status_code, media_type="application/json")

    @gateway.get("/{path:path}")
    async def read(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    @gateway.post("/{path:path}")
    async def write(request: Request, path: str) -> Response:
        return await forwarded(request, path)

    with serve(gateway) as url:
        yield url
