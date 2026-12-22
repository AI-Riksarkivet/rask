"""The HTTP status of each error code of the Lance Namespace spec, and how much of a server error a client is told."""

import json
from typing import Any

import pytest
from lance_namespace import ErrorCode, LanceNamespaceError, ServiceUnavailableError, UnsupportedOperationError
from lance_namespace.errors import InternalError

from lakehouse.problems.ns_errors import _STATUS, error_response, status_for


def _answered(exc: LanceNamespaceError) -> tuple[int, dict[str, Any]]:
    """The status and body a door answers `exc` with."""
    response = error_response(exc)
    return response.status_code, json.loads(bytes(response.body))


def test_every_sdk_error_code_is_mapped() -> None:
    """A new SDK may add a code, which would be answered 500 until it is mapped."""
    unmapped = [code.name for code in ErrorCode if code not in _STATUS]
    assert unmapped == [], f"ErrorCode members with no HTTP status (they answer 500): {unmapped}"


def test_an_unknown_code_still_defaults_to_500() -> None:
    assert status_for(9999) == 500


def test_an_unsupported_answer_keeps_its_message_because_it_is_a_capability_answer() -> None:
    """The message names the operation, which tells the caller to stop asking."""
    status, body = _answered(UnsupportedOperationError("alter_table_backfill_columns not implemented"))
    # The spec's UnsupportedOperationErrorResponse is a 406.
    assert status == 406
    assert body["detail"] == "alter_table_backfill_columns not implemented"
    assert body["error"] == body["detail"]


@pytest.mark.parametrize(
    ("exc", "words"),
    [
        pytest.param(InternalError("psycopg: connection to 10.0.0.4:5432 failed"), "Internal Server Error", id="a-fault"),
        pytest.param(ServiceUnavailableError("s3://rask-work unreachable"), "Service Unavailable", id="an-outage"),
    ],
)
def test_every_other_5xx_is_still_redacted(exc: LanceNamespaceError, words: str) -> None:
    """A server error's message may hold paths and addresses, so the client is told the status in words. They still tell an
    outage, which a retry may clear, from a fault."""
    _, body = _answered(exc)
    assert (body["detail"], body["error"]) == (words, words), body
