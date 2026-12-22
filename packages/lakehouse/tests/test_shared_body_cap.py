"""A body over the cap is refused before a handler buffers it, with the spec's problem body.

The cap keeps a write of many gigabytes out of memory. The middleware answers before the problem handlers can, so it
builds the body itself.
"""

from collections.abc import Iterator
from typing import Annotated, Any

import pytest
from fastapi import Body, FastAPI, Request
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode

from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from lakehouse.service_app.body_limit import BodySizeLimitMiddleware


CAP = 1000


def _capped_app() -> FastAPI:
    app = FastAPI(telemetry=FRAMEWORK_TELEMETRY_OFF)

    @app.post("/echo")
    async def _echo(request: Request) -> dict[str, int]:
        return {"len": len(await request.body())}

    @app.post("/parsed")
    async def _parsed(body: Annotated[dict[str, Any], Body()]) -> dict[str, int]:
        return {"len": len(body)}

    app.add_middleware(BodySizeLimitMiddleware, max_bytes=CAP)
    return app


def test_a_body_over_the_cap_is_refused_with_the_specs_problem_body() -> None:
    with TestClient(_capped_app()) as client:
        resp = client.post("/echo", content=b"x" * (CAP + 1))

    body = resp.json()
    assert (resp.status_code, resp.headers["content-type"]) == (413, "application/problem+json")
    assert (body["status"], body["code"], set(body)) == (413, int(ErrorCode.INVALID_INPUT), {"type", "title", "status", "detail", "code", "error"})


def test_a_body_at_the_cap_is_served() -> None:
    with TestClient(_capped_app()) as client:
        resp = client.post("/echo", content=b"x" * CAP)

    assert (resp.status_code, resp.json()) == (200, {"len": CAP})


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/echo", id="read-by-the-handler"),
        pytest.param("/parsed", id="read-by-fastapi-for-a-declared-body"),
    ],
)
def test_a_chunked_body_over_the_cap_is_refused_while_it_streams(path: str) -> None:
    """No Content-Length tells the size, so the bytes are counted as they arrive. When FastAPI reads the body for the route,
    it would answer a failed read with a 400 of its own."""

    def stream() -> Iterator[bytes]:
        for _ in range(4):
            yield b"x" * 500

    with TestClient(_capped_app()) as client:
        resp = client.post(path, content=stream())

    assert (resp.status_code, resp.json()["code"]) == (413, int(ErrorCode.INVALID_INPUT))
