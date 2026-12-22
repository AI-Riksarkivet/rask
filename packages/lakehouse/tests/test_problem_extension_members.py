"""An error may add members of its own to the problem body, and none of them may replace a standard one.

An operation that was partly applied says there what landed, since the detail of a 5xx is withheld (RFC 9457 §3.2).
"""

import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lakehouse.problems.envelope import PROBLEM_JSON
from lakehouse.problems.ns_errors import PartiallyAppliedError, install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF


def test_a_lance_error_extension_cannot_name_a_reserved_member() -> None:
    """An extension named `detail` could show what was withheld. `instance` is reserved even when no trace puts one there."""
    app = FastAPI(telemetry=FRAMEWORK_TELEMETRY_OFF)
    install_problem_handlers(app, logging.getLogger("test"))

    @app.get("/partial")
    async def partial() -> None:
        raise PartiallyAppliedError("half done at s3://b/k", extensions={"instance": "forged", "code": 0, "error": "leaked", "status": 200, "table": "a"})

    response = TestClient(app).get("/partial")

    assert (response.status_code, response.headers["content-type"]) == (503, PROBLEM_JSON)
    assert response.json() == {
        "type": "https://lance.org/problems/partiallyappliederror",
        "title": "PartiallyAppliedError",
        "status": 503,
        "detail": "Service Unavailable",
        "code": 17,
        "error": "Service Unavailable",
        "table": "a",
    }
