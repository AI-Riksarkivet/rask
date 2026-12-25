"""An update, a merge, a condition or a new column that would take more memory than one request may is refused before it starts.

Lance rewrites whole rows and reads in batches of rows, so a few rows of large values fill a pod. The limit here is
small, which makes 10 KB a large value: one request may take a third of 1.5 MiB.
"""

from collections.abc import Callable
from pathlib import Path

import httpx2
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


_TABLE = "/v1/table/lance_catalog$db$films"
_ROWS = 40
_UPDATE_ALL = "merge_insert?on=id&when_matched_update_all=true"
_DELETE_THE_REST = f"{_UPDATE_ALL}&when_not_matched_by_source_delete=true"


def _films(rows: int) -> pa.Table:
    film = pa.array([bytes([row]) * 10_000 for row in range(rows)], pa.large_binary())
    return pa.table({"id": pa.array(range(rows), pa.int64()), "label": ["new"] * rows, "film": film})


@pytest.fixture
def client(real_ns_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The catalog holding 40 films of 10 KB, in a pod of 1.5 MiB."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = _sent(real_ns_client, "create", _films(_ROWS))
    assert created.status_code == 200, created.text
    limit = tmp_path / "memory.max"
    limit.write_text(str(3 << 19))
    monkeypatch.setattr("lakehouse.lancekit.lance_session._CGROUP_V2", limit)
    return real_ns_client


def _sent(client: TestClient, door: str, rows: pa.Table, *, table: str = "films") -> httpx2.Response:
    return client.post(f"/v1/table/lance_catalog$db${table}/{door}", content=encode_arrow_stream(rows), headers={"content-type": ARROW_STREAM_MEDIA_TYPE})


def _update(client: TestClient, rows: int) -> httpx2.Response:
    return client.post(f"{_TABLE}/update", json={"updates": [["label", "'new'"]], "predicate": f"id < {rows}"})


def _merge_whole_rows(client: TestClient, rows: int) -> httpx2.Response:
    return _sent(client, _UPDATE_ALL, _films(rows))


def _merge_labels(client: TestClient, rows: int) -> httpx2.Response:
    return _sent(client, _UPDATE_ALL, _films(rows).drop_columns(["film"]))


def _merge_flags(client: TestClient, rows: int) -> httpx2.Response:
    """Rows of a key and 72 booleans, 17 bytes each."""
    flags = pa.table({"id": pa.array(range(rows), pa.int64())} | {f"b{column}": pa.array([True] * rows) for column in range(72)})
    _sent(client, "create?mode=ExistOk", flags[:1], table="flags")
    return _sent(client, _UPDATE_ALL, flags, table="flags")


_FILM_ADVICE = "Column 'film' holds most of a row; a blob column holds such values better"


@pytest.mark.parametrize(
    ("change", "asked", "fits", "advice"),
    [
        pytest.param(_update, _ROWS, 17, _FILM_ADVICE, id="an-update-reads-every-column"),
        pytest.param(_merge_whole_rows, _ROWS, 10, _FILM_ADVICE, id="a-merge-holds-the-rows-it-was-sent"),
        pytest.param(_merge_labels, _ROWS, 17, _FILM_ADVICE, id="a-merge-reads-the-columns-it-was-not-sent"),
        pytest.param(_merge_flags, 8_000, 6_168, "about 17 bytes", id="a-merge-of-values-smaller-than-a-byte"),
    ],
)
def test_a_rewrite_of_too_many_large_rows_is_told_how_many_fit(
    client: TestClient, change: Callable[[TestClient, int], httpx2.Response], asked: int, fits: int, advice: str
) -> None:
    refused = change(client, asked)

    problem = refused.json()
    assert (refused.status_code, problem.get("code"), problem.get("rows_that_fit")) == (400, 13, fits), refused.text
    assert advice in problem["detail"]
    assert [change(client, rows).status_code for rows in (fits + 1, fits)] == [400, 200]


def _index_the_key(client: TestClient) -> httpx2.Response:
    location = client.post(f"{_TABLE}/describe", json={}).json()["location"]
    lance.dataset(location).create_scalar_index("id", "BTREE")
    return _merge_labels(client, _ROWS)


def _send_every_column(client: TestClient) -> httpx2.Response:
    return _sent(client, _DELETE_THE_REST, _films(5))


@pytest.mark.parametrize(
    ("door", "rows", "remedy"),
    [
        pytest.param(_UPDATE_ALL, _ROWS, _index_the_key, id="an-index-on-the-key"),
        pytest.param(_DELETE_THE_REST, 5, _send_every_column, id="every-column-sent"),
    ],
)
def test_a_merge_that_would_read_too_much_of_the_table_lands_when_it_need_not_read_it(
    client: TestClient, door: str, rows: int, remedy: Callable[[TestClient], httpx2.Response]
) -> None:
    """A merge that deletes the rows it was not sent reads the whole table, so no smaller merge fits."""
    refused = _sent(client, door, _films(rows).drop_columns(["film"]))

    landed = remedy(client)

    assert (refused.status_code, refused.json()["code"]) == (400, 13), refused.text
    assert "Send every column of the table" in refused.json()["detail"]
    assert (landed.status_code, landed.json()["num_updated_rows"]) == (200, rows), landed.text


def _filtered(column: str) -> dict[str, object]:
    return {"k": 1, "vector": {}, "columns": {"column_names": ["id"]}, "filter": f"{column} is null"}


@pytest.mark.parametrize(
    ("door", "asked", "field"),
    [
        pytest.param("query", _filtered, "filter", id="a-query"),
        pytest.param(
            "query", lambda column: {"k": _ROWS, "vector": {}, "columns": {"column_aliases": {"bare": f"{column} is null"}}}, "aliases", id="an-alias"
        ),
        pytest.param("explain_plan", lambda column: {"query": _filtered(column)}, "query.filter", id="a-plan"),
        pytest.param("analyze_plan", _filtered, "filter", id="a-measured-plan"),
        pytest.param("update", lambda column: {"updates": [["id", "id"]], "predicate": f"{column} is null"}, "predicate", id="an-update"),
        pytest.param("delete", lambda column: {"predicate": f"{column} is null"}, "predicate", id="a-delete"),
        pytest.param("merge_insert?on=id&when_matched_update_all_filt=target.", _films(4), "when_matched_update_all_filt", id="the-rows-a-merge-updates"),
        pytest.param("merge_insert?on=id&when_not_matched_by_source_delete_filt=", _films(1)[:0], "delete_filt", id="the-rows-a-merge-of-none-deletes"),
    ],
)
def test_a_condition_on_large_values_is_refused_where_lance_reads_them_in_its_own_batches(
    client: TestClient, tmp_path: Path, door: str, asked: Callable[[str], dict[str, object]] | pa.Table, field: str
) -> None:
    """The count door chooses its batch, so it answers the same condition."""
    (tmp_path / "memory.max").write_text(str(700 << 10))

    def ask(column: str) -> httpx2.Response:
        if isinstance(asked, pa.Table):
            return _sent(client, f"{door}{column} is null", asked)
        return client.post(f"{_TABLE}/{door}", json=asked(column))

    refused = ask("film")

    assert refused.status_code == 400, refused.content[:300]
    assert refused.json()["code"] == 13
    assert field in refused.json()["detail"]
    assert ask("label").status_code == 200
    assert client.post(f"{_TABLE}/count_rows", json={"predicate": "film is not null"}).json() == _ROWS


@pytest.mark.parametrize(
    ("door", "body", "field"),
    [
        pytest.param(f"{_TABLE}/count_rows", lambda sql: {"predicate": sql}, "predicate", id="a-count"),
        pytest.param(f"{_TABLE}/add_columns", lambda sql: {"new_columns": [{"name": "x", "expression": sql}]}, "new_columns", id="a-new-column"),
        pytest.param("/management/v1/table/lance_catalog$db$films/erasure", lambda sql: {"predicate": sql, "retain_days": 0}, "predicate", id="an-erasure"),
    ],
)
def test_an_expression_is_refused_where_not_one_row_of_what_it_builds_fits(
    client: TestClient, door: str, body: Callable[[str], dict[str, object]], field: str
) -> None:
    """These doors choose how many rows Lance reads at a time. At one row a batch it still holds six."""

    def ask(copies: int) -> httpx2.Response:
        return client.post(door, json=body(f"length(repeat(encode(film, 'hex'), {copies})) > 1"))

    refused = ask(5)

    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == 13
    assert refused.json()["detail"].startswith(f"{field} takes about ")
    assert ask(4).is_success


def test_a_list_counts_by_its_items_and_a_text_of_its_size_as_a_text(client: TestClient) -> None:
    """A function may make wider items of a list, and at least a byte of a boolean, which Arrow keeps in a bit."""
    table = "/v1/table/lance_catalog$db$flags"
    named = pa.array([[("a", True)]] * 4, pa.map_(pa.string(), pa.bool_()))
    flags = encode_arrow_stream(pa.table({"flags": [[True] * 20_000] * 4, "named": named, "text": ["x" * 20_000] * 4}))
    assert client.post(f"{table}/create", content=flags, headers={"content-type": ARROW_STREAM_MEDIA_TYPE}).status_code == 200

    predicates = ["flags[1]", "named is not null", "coalesce(text, text) = 'x'", "array_has(flags, true)"]
    asked = [client.post(f"{table}/count_rows", json={"predicate": sql}) for sql in predicates]

    assert [answer.status_code for answer in asked] == [200, 200, 200, 400], [answer.text for answer in asked]
