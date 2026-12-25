"""A JSON column value that Lance cannot store as written is refused before Lance reads it.

Lance parses the value deep in the write, also inside a list or a map. Broken JSON or a repeated name fails there with a
plain `OSError`, `NaN` is stored as null, and thousands of nested levels kill the process (pylance 15).
"""

from typing import TYPE_CHECKING

import httpx2
import lance
import pyarrow as pa
import pytest

from catalog.services.tables.writes import MAX_JSON_NESTING
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


if TYPE_CHECKING:
    from fastapi.testclient import TestClient


def _json(*docs: str) -> pa.Array:
    return pa.array(docs, type=pa.json_(pa.utf8()))


def _rows(row: int, doc: pa.Array) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array([row], pa.int64()), "doc": doc}))


def _write(client: TestClient, door: str, body: bytes) -> httpx2.Response:
    return client.post(f"/v1/table/{door}", content=body, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})


def _version(client: TestClient) -> int:
    return lance.dataset(client.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["table_uri"]).version


@pytest.mark.parametrize(
    ("door", "body", "refusal"),
    [
        pytest.param("lance_catalog$db$t/insert", _rows(2, _json("{not json")), "column 'doc' holds a value that is not JSON at position 0", id="insert"),
        pytest.param(
            "lance_catalog$db$t/merge_insert?on=id&when_not_matched_insert_all=true",
            _rows(2, _json("{not json")),
            "column 'doc' holds a value that is not JSON at position 0",
            id="merge_insert",
        ),
        pytest.param(
            "lance_catalog$db$fresh/create",
            _rows(2, pa.ListArray.from_arrays(pa.array([0, 1], pa.int32()), _json("{not json"), mask=pa.array([True]))),
            "column 'doc[]' holds a value that is not JSON at position 0",
            id="beneath-a-null-list",
        ),
        pytest.param(
            "lance_catalog$db$fresh/create",
            _rows(2, pa.MapArray.from_arrays(pa.array([0, 1], pa.int32()), pa.array(["k"]), _json("{not json"))),
            "column 'doc[].value' holds a value that is not JSON at position 0",
            id="a-maps-value",
        ),
        pytest.param(
            "lance_catalog$db$t/insert",
            _rows(2, _json("[" * (MAX_JSON_NESTING + 1) + "]" * (MAX_JSON_NESTING + 1))),
            "column 'doc' holds a value that is not JSON at position 0: it nests 129 deep, over the 128 levels a value may",
            id="nested-a-level-past-the-bound",
        ),
        pytest.param(
            "lance_catalog$db$t/insert",
            _rows(2, _json('{"a": NaN}')),
            "column 'doc' holds a value that is not JSON at position 0: NaN",
            id="a-constant-json-lacks",
        ),
        pytest.param(
            "lance_catalog$db$t/insert",
            _rows(2, _json('[{"a": 1, "\\u0061": 2}]')),
            "column 'doc' holds a value that is not JSON at position 0: an object names 'a' twice",
            id="one-name-twice-in-an-object",
        ),
        pytest.param(
            "lance_catalog$db$t/insert",
            _rows(2, _json("{" + ",".join([f'"{"a" * 100_000}": 1'] * 2) + "}")),
            "column 'doc' holds a value that is not JSON at position 0: an object names 'aaa",
            id="one-long-name-twice",
        ),
    ],
)
def test_a_value_that_is_not_json_is_refused_and_nothing_is_written(real_ns_client: TestClient, door: str, body: bytes, refusal: str) -> None:
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    deepest = "[" * MAX_JSON_NESTING + '"[{"' + "]" * MAX_JSON_NESTING
    assert _write(real_ns_client, "lance_catalog$db$t/create", _rows(1, _json(deepest))).status_code == 200
    before = _version(real_ns_client)

    refused = _write(real_ns_client, door, body)

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (400, "application/problem+json", 13), refused.text
    assert refused.json()["detail"].startswith(refusal), refused.text
    assert len(refused.content) < 2_000, "the refusal quotes a caller's value whole"
    assert _version(real_ns_client) == before
    assert real_ns_client.post("/v1/table/lance_catalog$db$fresh/exists", json={}).status_code == 404
