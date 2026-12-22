"""A query asking for more rows than the catalog can hold in memory is refused before any row is read.

Lance builds the whole answer in memory first, and the spec sets no upper limit on `k`, where 0 means every row. The
limit follows from the width of a row, so a few wide rows are enough to reach it.
"""

import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_DIM = 1024
_U32_OVER = 2**32


def _wide_table(rows: int) -> bytes:
    values = pa.array([0.5] * (rows * _DIM), pa.float32())
    table = pa.table({"id": pa.array(range(rows), pa.int64()), "vec": pa.FixedSizeListArray.from_arrays(values, _DIM)})
    return encode_arrow_stream(table)


@pytest.fixture
def client(real_ns_client: TestClient) -> TestClient:
    """The catalog holding `lance_catalog$wide$t`, 8 rows of a vector column. A server fault is answered 500, as a caller
    would see it, and not raised."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$wide/create", json={}).status_code == 200
    created = real_ns_client.post("/v1/table/lance_catalog$wide$t/create", content=_wide_table(8), headers=_ARROW)
    assert created.status_code == 200, created.text
    return TestClient(real_ns_client.app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("door", "body"),
    [
        pytest.param("query", {"k": 0, "vector": {}}, id="query-k0-every-row"),
        pytest.param("query", {"k": _U32_OVER, "vector": {}}, id="query-k-above-u32"),
        pytest.param("query", {"k": 1, "offset": _U32_OVER, "vector": {}}, id="query-offset-above-u32"),
        pytest.param("analyze_plan", {"k": 0, "vector": {}}, id="analyze-k0-every-row"),
    ],
)
def test_an_unbounded_row_count_is_refused_as_invalid_input(client: TestClient, door: str, body: dict[str, object]) -> None:
    response = client.post(f"/v1/table/lance_catalog$wide$t/{door}", json=body)

    problem = response.json() if response.headers["content-type"].startswith("application/problem+json") else {}
    assert (response.status_code, problem.get("code")) == (400, 13), response.text[:300]


def test_a_query_refused_for_its_size_is_told_how_many_rows_fit(client: TestClient) -> None:
    """The number is a member of its own, so that a client can ask again without reading the sentence."""

    def asked(k: int) -> dict[str, object]:
        answer = client.post("/v1/table/lance_catalog$wide$t/query", json={"k": k, "vector": {}})
        return {"status": answer.status_code} | (answer.json() if answer.status_code != 200 else {})

    refused = asked(100_000)
    fits = refused.get("rows_that_fit")

    assert (refused["status"], refused["code"], type(fits)) == (400, 13, int), refused
    assert [asked(k)["status"] for k in (int(str(fits)), int(str(fits)) + 1)] == [200, 400]
