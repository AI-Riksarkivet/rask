"""No log line repeats a person's identifier that stands in a caller's expression or in a row.

An erasure does not reach the logs, and Lance's error texts quote the expression and the value it could not cast
(pylance 15).
"""

import logging
from collections.abc import Callable

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


_TABLE = "lance_catalog$db$subjects"
_IDENTIFIER = "19800101-1234"
_PREDICATE = f"pii = '{_IDENTIFIER}'"
#: A cast that fails on the value in the row.
_CAST = "CAST(name AS BIGINT)"


def _erases(client: TestClient) -> list[int]:
    """An erasure refused while `pii` holds numbers, then made and verified once the column holds text.

    The verification also reads the tagged old version, where the predicate fails again.
    """
    erasure = f"/management/v1/table/{_TABLE}/erasure"
    assert client.post(f"/v1/table/{_TABLE}/tags/create", json={"tag": "numbers", "version": 1}).status_code == 200
    refused = client.post(erasure, json={"predicate": _PREDICATE})
    dropped = client.post(f"/v1/table/{_TABLE}/drop_columns", json={"columns": ["pii"]})
    added = client.post(f"/v1/table/{_TABLE}/add_columns", json={"new_columns": [{"name": "pii", "expression": "'bob'"}]})
    recorded = client.post(erasure, json={"predicate": _PREDICATE})
    verified = client.post(f"{erasure}/{recorded.json()['obligation_id']}/verify", json={"predicate": _PREDICATE})
    assert '"untagged"' in verified.text, f"the verification read no tagged version, so it had nothing to log: {verified.text}"
    return [answer.status_code for answer in (refused, dropped, added, recorded, verified)]


def _casts_a_value(client: TestClient) -> list[int]:
    """Every door that evaluates an expression, given a value that does not cast."""
    asked = {
        "delete": {"predicate": f"{_CAST} = 1"},
        "update": {"updates": [["pii", "0"]], "predicate": f"{_CAST} = 1"},
        "count_rows": {"predicate": f"{_CAST} = 1"},
        "query": {"vector": {}, "k": 5, "filter": f"{_CAST} = 1"},
        "add_columns": {"new_columns": [{"name": "n", "expression": _CAST}]},
    }
    return [client.post(f"/v1/table/{_TABLE}/{door}", json=body).status_code for door, body in asked.items()]


@pytest.mark.parametrize(
    ("ask", "answers"),
    [pytest.param(_erases, [400, 200, 200, 202, 200], id="an-erasure"), pytest.param(_casts_a_value, [400] * 5, id="a-value-that-does-not-cast")],
)
def test_no_log_line_repeats_the_identifier(
    real_ns_client: TestClient, caplog: pytest.LogCaptureFixture, ask: Callable[[TestClient], list[int]], answers: list[int]
) -> None:
    client = TestClient(real_ns_client.app, raise_server_exceptions=False)
    assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    rows = encode_arrow_stream(pa.table({"pii": pa.array([1], pa.int64()), "name": [_IDENTIFIER]}))
    created = client.post(f"/v1/table/{_TABLE}/create", content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    caplog.clear()

    with caplog.at_level(logging.INFO):
        answered = ask(client)

    as_written = logging.Formatter()
    repeated = [record.getMessage() for record in caplog.records if _IDENTIFIER in f"{as_written.format(record)} {vars(record)}"]
    assert repeated == [], "a log line repeats the identifier"
    assert answered == answers
