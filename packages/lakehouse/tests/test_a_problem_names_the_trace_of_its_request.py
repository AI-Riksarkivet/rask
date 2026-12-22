"""An error body's `instance` is the W3C trace id of the request it answers.

A 5xx detail is redacted to "Internal Server Error", so the trace id is all a caller can give an operator to find the fault.
"""

import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode, TableNotFoundError
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider

from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF


TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = {"traceparent": f"00-{TRACE_ID}-00f067aa0ba902b7-01"}


def _app(*, traced: bool) -> FastAPI:
    app = FastAPI(telemetry=FRAMEWORK_TELEMETRY_OFF)
    install_problem_handlers(app, logging.getLogger("test"))

    @app.get("/missing")
    def missing() -> None:
        raise TableNotFoundError("Table not found: g$t")

    @app.get("/crash")
    def crash() -> None:
        raise RuntimeError("a fault whose text is never answered")

    if traced:
        FastAPIInstrumentor.instrument_app(app, tracer_provider=TracerProvider())
    return app


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [pytest.param("/missing", 404, ErrorCode.TABLE_NOT_FOUND, id="a-domain-error"), pytest.param("/crash", 500, ErrorCode.INTERNAL, id="a-redacted-fault")],
)
def test_a_problem_names_its_code_and_the_trace_of_its_request(path: str, status: int, code: ErrorCode) -> None:
    response = TestClient(_app(traced=True), raise_server_exceptions=False).get(path, headers=TRACEPARENT)

    body = response.json()
    assert (response.status_code, body.get("code"), body.get("instance")) == (status, code, TRACE_ID), response.text


def test_a_problem_names_no_occurrence_when_nothing_traces_the_request() -> None:
    response = TestClient(_app(traced=False)).get("/missing", headers=TRACEPARENT)

    assert "instance" not in response.json(), response.text
