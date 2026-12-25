"""An error body's `instance` is the W3C trace id of the request it answers, and the body is counted by its error.

A 5xx detail is redacted to "Internal Server Error", so the trace id is all a caller can give an operator to find the fault.
"""

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode, TableNotFoundError
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider

from lakehouse.problems import envelope
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from lakehouse.service_app.body_limit import BodySizeLimitMiddleware
from tests.exported_points import Exported


TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = {"traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"}


def _app(*, traced: bool) -> FastAPI:
    app = FastAPI(telemetry=FRAMEWORK_TELEMETRY_OFF)
    install_problem_handlers(app, logging.getLogger("test"))
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=4)

    @app.post("/missing/{name}")
    def missing(name: str) -> None:
        raise TableNotFoundError(f"Table not found: {name}")

    @app.post("/crash")
    def crash() -> None:
        raise RuntimeError("a fault whose text is never answered")

    if traced:
        FastAPIInstrumentor.instrument_app(app, tracer_provider=TracerProvider())
    return app


@pytest.mark.parametrize(
    ("path", "body", "status", "code", "counted"),
    [
        pytest.param(
            "/missing/g$t",
            b"",
            404,
            ErrorCode.TABLE_NOT_FOUND,
            {"error.type": "TableNotFoundError", "lance.app.error_code": 4, "http.route": "/missing/{name}"},
            id="a-domain-error",
        ),
        pytest.param(
            "/crash", b"", 500, ErrorCode.INTERNAL, {"error.type": "InternalError", "lance.app.error_code": 18, "http.route": "/crash"}, id="a-redacted-fault"
        ),
        pytest.param(
            "/missing/g$t",
            b"large",
            413,
            ErrorCode.INVALID_INPUT,
            {"error.type": "Payload Too Large", "lance.app.error_code": 13, "http.route": "/missing/{name}"},
            id="a-layer-outside-the-app",
        ),
        # The path is the caller's to choose, so the count must not carry it.
        pytest.param("/nowhere", b"", 404, ErrorCode.UNSUPPORTED, {"error.type": "Not Found", "lance.app.error_code": 0}, id="a-path-with-no-route"),
    ],
)
def test_a_problem_names_its_code_and_the_trace_of_its_request_and_is_counted_by_its_error(
    path: str, body: bytes, status: int, code: ErrorCode, counted: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    exported = Exported()
    monkeypatch.setattr(envelope, "_answered", exported.meter.create_counter("problems.answered"))

    response = TestClient(_app(traced=True), raise_server_exceptions=False).post(path, content=body, headers=TRACEPARENT)

    problem = response.json()
    assert (response.status_code, problem.get("code"), problem.get("instance")) == (status, code, TRACE_ID), response.text
    assert exported.points("problems.answered") == [(counted, 1)]


def test_a_problem_names_no_occurrence_when_nothing_traces_the_request() -> None:
    response = TestClient(_app(traced=False)).post("/missing/g$t", headers=TRACEPARENT)

    assert "instance" not in response.json(), response.text
