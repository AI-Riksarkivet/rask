"""A caller's mistake gets the spec's error code, and a request the catalog can serve only in part is refused.

A generated Lance client acts on `code`, so a 500 would tell it the server broke, and a 200 would hide the part that was
dropped.
"""

import re
from collections.abc import Callable
from typing import Any

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from catalog.api import owed_steps
from catalog.api.ticks import Tick
from catalog.core.config import get_settings
from catalog.services.request_lease import LEASE
from catalog.services.tables import creation
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests import seeding
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
JSON = {"content-type": "application/json"}
T = "/v1/table/lance_catalog$g$t"
M = "/management/v1/table/lance_catalog$g$t"
_VECTOR: dict[str, Any] = {}


def _rows(n: int = 3) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(range(n), pa.int64())}))


@pytest.fixture
def client(real_ns_client: TestClient) -> TestClient:
    """A table `g$t` of three rows with a branch `b`, and a child namespace `g$child`."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$g/create", json={}).status_code == 200
    assert real_ns_client.post("/v1/namespace/lance_catalog$g$child/create", json={}).status_code == 200
    assert real_ns_client.post(f"{T}/create", content=_rows(), headers=ARROW).status_code == 200
    assert real_ns_client.post(f"{T}/branches/create", json={"name": "b"}).status_code == 200
    return real_ns_client


_LIST_VIEW = encode_arrow_stream(pa.table({"x": pa.array([[1], [2]], pa.list_view(pa.int64()))}))
_VIRTUAL = {"udf": "x", "udf_name": "f", "udf_version": "1", "input_columns": ["id"], "output_type": "int"}
_ADD_COLUMNS_VIRTUAL = {
    "input_columns": ["id"],
    "outputs": [{"column": "o", "struct_field": "o", "data_type": {"type": "int64"}, "nullable": True}],
    "image": "udf",
    "udf": "eA==",
    "udf_name": "f",
    "udf_version": "1",
}


@pytest.mark.parametrize(
    ("send", "status", "code"),
    [
        pytest.param(lambda c: c.post(f"{T}/exists", json={"version": 999}), 404, 11, id="exists-a-version-the-table-lacks"),
        pytest.param(lambda c: c.get("/v1/namespace/$/list?limit=0"), 400, 13, id="namespace-list-limit-zero"),
        pytest.param(lambda c: c.get("/v1/namespace/lance_catalog$g/table/list?limit=0"), 400, 13, id="table-list-limit-zero"),
        pytest.param(
            lambda c: c.post(f"{T}/alter_columns", json={"alterations": [{"path": "id", "virtual_column": _VIRTUAL}]}), 406, 0, id="alter-a-virtual-column"
        ),
        pytest.param(lambda c: c.post(f"{T}/query", json={"k": 1, "filter": "nope > 1", "vector": _VECTOR}), 404, 12, id="query-filters-an-absent-column"),
        pytest.param(
            lambda c: c.post(f"{T}/explain_plan", json={"query": {"k": 1, "filter": "id >>> (", "vector": _VECTOR}}),
            400,
            13,
            id="explain-a-filter-that-does-not-parse",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/analyze_plan", json={"k": 1, "filter": "id = 'x' + 1", "vector": _VECTOR}), 400, 13, id="analyze-a-mistyped-literal"
        ),
        pytest.param(
            lambda c: c.post("/v1/table/lance_catalog$g$lv/create", content=_LIST_VIEW, headers=ARROW), 400, 13, id="create-a-type-lance-does-not-store"
        ),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "x", "expression": "id + 1", "computed": "id + 2"}]}),
            406,
            0,
            id="add-a-column-an-expression-and-computed-both-declare",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "x", "expression": "id + 1", "virtual_column": _ADD_COLUMNS_VIRTUAL}]}),
            406,
            0,
            id="add-a-column-an-expression-and-a-virtual-column-both-declare",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "x", "expression": "id + 1"}, {"name": "y"}]}),
            400,
            13,
            id="add-a-column-beside-one-nothing-declares",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "x", "expression": "id + 1"}, {"name": "x", "expression": "id + 2"}]}),
            400,
            13,
            id="add-one-column-twice",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/merge_insert?on=&when_matched_update_all=true", content=_rows(), headers=ARROW), 400, 13, id="merge-on-an-empty-key"
        ),
        pytest.param(
            lambda c: c.post(f"{T}/merge_insert?on=id&when_matched_update_all=true&timeout=30s", content=_rows(), headers=ARROW),
            406,
            0,
            id="merge-a-timeout-the-catalog-does-not-hold",
        ),
        # Only a create keeps table properties, in the schema metadata.
        pytest.param(
            lambda c: c.post("/v1/table/lance_catalog$g$d/declare", json={"properties": {"owner": "alice"}}), 406, 0, id="declare-properties-kept-nowhere"
        ),
        pytest.param(
            lambda c: c.post("/v1/table/lance_catalog$g$r/register", json={"location": "elsewhere", "properties": {"owner": "alice"}}),
            406,
            0,
            id="register-properties-kept-nowhere",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/update", json={"updates": [["id", "id + 1"]], "properties": {"owner": "alice"}}), 406, 0, id="update-properties-kept-nowhere"
        ),
        pytest.param(lambda c: c.post(f"{T}/query", content=b"k=1", headers={"content-type": "text/plain"}), 400, 13, id="query-a-body-that-is-not-json"),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"predicate": "nope = 1"}), 404, 12, id="count-by-an-absent-column"),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"predicate": ""}), 400, 13, id="count-by-an-empty-predicate"),
        # Values no store can keep: a NUL, a lone surrogate, an integer past 64 bits.
        pytest.param(lambda c: c.post("/v1/namespace/lance_catalog$a%00b/describe", json={}), 400, 13, id="a-nul-in-a-path"),
        pytest.param(lambda c: c.post(f"{T}/tags/create", json={"tag": "a\0b", "version": 1}), 400, 13, id="a-nul-in-a-body"),
        pytest.param(lambda c: c.post(f"{T}/describe", content=b'{"tag": "\\ud800"}', headers=JSON), 400, 13, id="a-lone-surrogate-in-a-body"),
        pytest.param(
            lambda c: c.post("/v1/namespace/lance_catalog$g$s/create", content=b'{"properties": {"\\ud800": "v"}}', headers=JSON),
            400,
            13,
            id="a-lone-surrogate-in-a-key",
        ),
        pytest.param(lambda c: c.post(f"{T}/describe", json={"version": 2**63}), 400, 13, id="a-version-past-64-bits-in-a-body"),
        pytest.param(lambda c: c.get(f"{M}/provenance?version={2**63}"), 400, 13, id="a-version-past-64-bits-in-a-query"),
        pytest.param(lambda c: c.post(f"{T}/delete", json={"predicate": "id = 1", "branch": ""}), 400, 13, id="delete-on-an-empty-branch"),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"branch": ""}), 400, 13, id="count-on-an-empty-branch"),
        pytest.param(lambda c: c.post(f"{T}/tags/update", json={"tag": "", "version": 1}), 400, 13, id="move-an-empty-tag"),
        pytest.param(lambda c: c.post(f"{T}/alter_columns", json={"alterations": [{"path": "id"}]}), 400, 13, id="alter-a-column-in-nothing"),
    ],
)
def test_an_edge_path_answers_the_spec_code(client: TestClient, send: Callable[[TestClient], Any], status: int, code: int) -> None:
    response = send(client)

    problem = response.json() if response.headers.get("content-type") == "application/problem+json" else {}
    assert (response.status_code, problem.get("code")) == (status, code), response.text[:500]
    detail = problem.get("detail", "")
    assert "file://" not in detail, "a refusal's detail names the table's storage location"
    assert re.search(r"\.rs:\d+", detail) is None, "a refusal's detail names a Rust source location of Lance's build"


@pytest.mark.parametrize(
    ("send", "names_a_namespace"),
    [
        pytest.param(lambda c: c.post("/v1/table/lance_catalog$g$child/create", content=_rows(), headers=ARROW), True, id="a-namespace-holds-the-id"),
        pytest.param(lambda c: c.post(f"{T}/declare", json={}), False, id="a-table-holds-the-id"),
    ],
)
def test_a_create_at_a_held_id_names_its_holder(client: TestClient, send: Callable[[TestClient], Any], names_a_namespace: bool) -> None:
    response = send(client)

    assert (response.status_code, response.json()["code"]) == (409, 5), response.text
    assert ("a namespace already holds the id" in response.json()["detail"]) is names_a_namespace, response.text


def test_a_querys_probe_range_reaches_the_plan(client: TestClient) -> None:
    values = pa.array([float(i % 97) for i in range(512 * 4)], pa.float32())
    rows = encode_arrow_stream(pa.table({"id": pa.array(range(512), pa.int64()), "vec": pa.FixedSizeListArray.from_arrays(values, 4)}))
    assert client.post("/v1/table/lance_catalog$g$v/create", content=rows, headers=ARROW).status_code == 200
    location = client.post("/v1/table/lance_catalog$g$v/describe", json={}).json()["location"]
    lance.dataset(location).create_index("vec", "IVF_FLAT", num_partitions=4)
    query = {"k": 2, "vector": {"single_vector": [1.0, 2.0, 3.0, 4.0]}, "vector_column": "vec", "minimum_nprobes": 2, "maximum_nprobes": 3}

    explained = client.post("/v1/table/lance_catalog$g$v/explain_plan", json={"query": query})

    assert explained.status_code == 200, explained.text
    assert "minimum_nprobes=2, maximum_nprobes=Some(3)" in explained.json(), explained.text


def test_a_detailed_describe_answers_the_tables_stats(client: TestClient) -> None:
    assert client.post(f"{T}/delete", json={"predicate": "id = 0"}).status_code == 200

    described = client.post(f"{T}/describe", json={"load_detailed_metadata": True})

    assert described.json()["stats"] == {"num_deleted_rows": 1, "num_fragments": 1}, described.text


def test_a_branch_overwrite_reports_the_rows_it_wrote(client: TestClient) -> None:
    inserted = client.post(f"{T}/insert?mode=overwrite&branch=b", content=_rows(5), headers=ARROW)

    assert inserted.json()["num_inserted_rows"] == 5, inserted.text


def test_an_existok_create_that_loses_the_race_keeps_the_winners_table(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither create finds a table, and the winner's lands before the loser declares its own."""
    declare = creation.declare_table

    def declared_after_the_winner(*args: Any, **kwargs: Any) -> creation.Declared:  # noqa: ANN401 — passed through to declare_table
        monkeypatch.setattr(creation, "declare_table", declare)
        assert client.post("/v1/table/lance_catalog$g$race/create?mode=ExistOk", content=_rows(2), headers=ARROW).status_code == 200
        return declare(*args, **kwargs)

    monkeypatch.setattr(creation, "declare_table", declared_after_the_winner)

    lost = client.post("/v1/table/lance_catalog$g$race/create?mode=ExistOk", content=_rows(7), headers=ARROW)

    assert (lost.status_code, lost.json()["version"]) == (200, 1), lost.text
    assert client.post("/v1/table/lance_catalog$g$race/count_rows", json={}).text == "2"


class _Panic(BaseException):
    """Stands in for the exception of a Rust panic, which is a `BaseException` that `except Exception` does not catch."""


def test_a_panic_in_the_first_write_answers_500_and_leaves_the_name_free(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    write = creation._write_blob

    def panics(*args: Any, **kwargs: Any) -> object:  # noqa: ANN401 — the write's own signature
        raise _Panic("not yet implemented")

    monkeypatch.setattr(creation, "_write_blob", panics)
    panicked = TestClient(client.app, raise_server_exceptions=False).post("/v1/table/lance_catalog$g$p/create", content=_rows(), headers=ARROW)
    monkeypatch.setattr(creation, "_write_blob", write)

    assert (panicked.status_code, panicked.json()["code"]) == (500, 18), panicked.text
    assert client.post("/v1/table/lance_catalog$g$p/create", content=_rows(), headers=ARROW).status_code == 200, "the panicked create left its name declared"


def test_a_first_write_that_fails_once_the_catalog_settled_its_create_keeps_the_declared_table(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """The create took longer than its lease, and the catalog's timer settled it as a declared table. Dropping that table
    when the write fails would leave a row without a table, and a name no retry could use."""
    write = creation._write_blob

    def settled_then_refused(*_args: Any, **_kwargs: Any) -> object:  # noqa: ANN401 — the write's own signature
        for owed in seeding.owed_tables(catalog_database.url):
            seeding.age_table_step(catalog_database.url, owed, by=2 * LEASE)
        assert client.portal is not None
        assert client.portal.call(owed_steps.tick, Tick(app_of(client), get_settings())).settled == 1
        raise OSError("the store refused the write")

    monkeypatch.setattr(creation, "_write_blob", settled_then_refused)
    failed = TestClient(client.app, raise_server_exceptions=False).post("/v1/table/lance_catalog$g$s/create", content=_rows(), headers=ARROW)
    monkeypatch.setattr(creation, "_write_blob", write)

    described = client.post("/v1/table/lance_catalog$g$s/describe", json={})
    held = [row.owed_step for row in seeding.tables(catalog_database.url) if row.name == "lance_catalog$g$s"]
    assert (failed.status_code, described.status_code, held) == (500, 200, [None]), described.text
