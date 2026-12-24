"""A query asking for more rows than the catalog can hold in memory is refused before any row is read.

Lance builds the whole answer in memory first, and the spec sets no upper limit on `k`, where 0 means every row. The
limit follows from the width of a row, so a few wide rows are enough to reach it.
"""

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
_DIM = 1024
_U32_OVER = 2**32


def _wide_table(rows: int) -> bytes:
    """Each row's vector repeats its id, so a search from 0 finds the rows in the order of their ids. `many` holds two
    vectors a row."""
    values = pa.array([float(row) for row in range(rows) for _ in range(_DIM)], pa.float32())
    many = pa.array([[[float(row)] * 2] * 2 for row in range(rows)], pa.list_(pa.list_(pa.float32(), 2)))
    table = pa.table({"id": pa.array(range(rows), pa.int64()), "vec": pa.FixedSizeListArray.from_arrays(values, _DIM), "many": many})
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


@pytest.mark.parametrize(
    ("query", "searches", "skipped"),
    [
        pytest.param({"vector": {}, "offset": 100}, 1, 0, id="a-read-does-not-hold-what-it-skips"),
        pytest.param({"vector": {"single_vector": [0.0] * _DIM}, "vector_column": "vec", "offset": 100}, 1, 100, id="a-search-finds-what-it-skips"),
        pytest.param({"vector": {"multi_vector": [[0.0] * _DIM] * 3}, "vector_column": "vec"}, 3, 0, id="each-vector-of-a-batch-finds-its-own-rows"),
        pytest.param({"vector": {"multi_vector": [[0.0] * 2] * 3}, "vector_column": "many"}, 1, 0, id="the-vectors-of-a-multivector-search-share-theirs"),
    ],
)
def test_a_query_refused_for_its_size_is_told_how_many_rows_fit(client: TestClient, query: dict[str, object], searches: int, skipped: int) -> None:
    """The number is a member of its own, so that a client can ask again without reading the sentence."""

    def asked(k: int, query: dict[str, object]) -> dict[str, object]:
        answer = client.post("/v1/table/lance_catalog$wide$t/query", json={"k": k, "columns": {"column_names": ["id", "vec"]}, **query})
        return {"status": answer.status_code} | (answer.json() if answer.status_code != 200 else {})

    one_answer_holds = int(str(asked(100_000, {"vector": {}})["rows_that_fit"]))
    refused = asked(100_000, query)
    fits = one_answer_holds // searches - skipped

    assert (refused["status"], refused.get("code"), refused.get("rows_that_fit")) == (400, 13, fits), refused
    assert [asked(k, query)["status"] for k in (fits, fits + 1)] == [200, 400]


_SEARCH = {"k": 3, "vector": {"single_vector": [0.0] * _DIM}, "vector_column": "vec", "columns": {"column_names": ["id"]}}


@pytest.mark.parametrize(
    ("asked", "pages"),
    [
        pytest.param({}, [[0, 1, 2], [3, 4, 5], [6, 7]], id="no-filter"),
        pytest.param({"filter": "id % 4 != 1", "prefilter": True}, [[0, 2, 3], [4, 6, 7], []], id="filtered-before-the-search"),
        pytest.param({"ef": 6, "refine_factor": 2}, [[0, 1, 2], [3, 4, 5], [6, 7]], id="an-ef-of-one-refined-page"),
    ],
)
def test_the_pages_of_a_vector_search_follow_each_other(client: TestClient, asked: dict[str, object], pages: list[list[int]]) -> None:
    """The index is of the kind that reads `ef`, and refuses one below the rows it is to find."""
    location = client.post("/v1/table/lance_catalog$wide$t/describe", json={}).json()["location"]
    lance.dataset(location).create_index("vec", "IVF_HNSW_SQ", num_partitions=1)

    answers = [client.post("/v1/table/lance_catalog$wide$t/query", json={**_SEARCH, "offset": offset, **asked}) for offset in (0, 3, 6)]

    assert [answer.status_code for answer in answers] == [200] * 3, [answer.text[:300] for answer in answers]
    assert [pa.ipc.open_file(answer.content).read_all()["id"].to_pylist() for answer in answers] == pages


@pytest.mark.parametrize(
    ("columns", "answer"),
    [
        pytest.param({"column_names": ["id", "_distance"]}, {"id": [0, 1, 2], "_distance": [0.0, 1024.0, 4096.0]}, id="by-name"),
        pytest.param(
            {"column_aliases": {"n": "id", "near": "1 - _distance"}},
            {"n": [0, 1, 2], "near": [1.0, -1023.0, -4095.0], "_distance": [0.0, 1024.0, 4096.0]},
            id="in-an-expression",
        ),
    ],
)
def test_a_search_answers_the_distance_among_the_columns_asked_for(client: TestClient, columns: dict[str, object], answer: dict[str, list[float]]) -> None:
    """Lance adds the column to the answer of a vector search, so the size limit finds none of that name in the table."""
    asked = {**_SEARCH, "columns": columns}

    found, analyzed = (client.post(f"/v1/table/lance_catalog$wide$t/{door}", json=asked) for door in ("query", "analyze_plan"))

    assert (found.status_code, analyzed.status_code) == (200, 200), (found.text[:300], analyzed.text[:300])
    assert pa.ipc.open_file(found.content).read_all().to_pydict() == answer


def test_a_vector_search_that_would_lose_rows_between_its_pages_is_refused(client: TestClient) -> None:
    """Without `prefilter` Lance filters the rows it found, and then skips the offset among those left."""
    refused = client.post("/v1/table/lance_catalog$wide$t/query", json={**_SEARCH, "offset": 3, "filter": "id % 4 != 1"})

    assert (refused.status_code, refused.json()["code"]) == (400, 13), refused.text
    assert "send `prefilter: true`" in refused.json()["detail"]
