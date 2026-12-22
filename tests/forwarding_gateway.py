"""A proxy in front of a real upstream, forwarding each GET and POST unless a test's hook answers in its place, so a test
can stage a lost answer or an upstream that stopped answering."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager

import httpx
from fastapi import FastAPI, Request, Response

from tests.live_server import serve


#: Given a request's method, path and body: the response to send without forwarding, or None to forward it.
type BeforeForwarding = Callable[[str, str, bytes], Awaitable[Response | None]]
#: Given a request's method, path and the upstream's answer: the response to send instead, or None to send that answer.
type AfterForwarding = Callable[[str, str, httpx.Response], Awaitable[Response | None]]


async def _forward_unchanged(_method: str, _path: str, _body: bytes) -> Response | None:
    return None


async def _answer_unchanged(_method: str, _path: str, _answered: httpx.Response) -> Response | None:
    return None


@contextmanager
def forwarding_gateway(upstream: str, *, before: BeforeForwarding = _forward_unchanged, after: AfterForwarding = _answer_unchanged) -> Generator[str]:
    """Serve a gateway in front of `upstream`; yields its base URL."""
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
