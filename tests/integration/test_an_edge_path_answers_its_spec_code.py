"""[[LH-258]] Each edge path a stock client reaches answers the spec's code, on the real catalog app over real pylance.

A generated Lance client dispatches on `code` (`lance_docs/ns_catalog/spec.yaml` ErrorResponse), so a caller's mistake
answered 500 code 18 tells it the server broke, and a request answered 200 with part of it dropped tells it nothing.
Each case below is one path that did one of those (measured 2026-10-25 against main 1585bf91): a pinned
TableExists answered for the latest version, a namespace listing served `limit=0`, a `virtual_column` alter, a typo in a
query's filter and a list_view column each answered 500, a detailed describe left out `stats`, and a branch Overwrite's
row count is the one a client reads to confirm the replace. A query refusal's detail names no storage location.
An add_columns entry is added as it declares or the request is refused ([[LH-537]]): an entry declaring `computed` or
`virtual_column` beside an `expression` asks for a column the backend cannot make (406), and an entry declaring nothing
or a column named twice is malformed (400), since filling the first from its expression or dropping the others answers
success for a request the door did not serve. An empty merge key is the caller's mistake (400). A query's
`minimum_nprobes` and `maximum_nprobes` reach the plan as asked ([[LH-595]]), and a query body that is not JSON keeps
the door's own 400 ([[LH-573]]).

The races and the panic are driven where they happen: a competing ExistOk create lands between the door's probe and its
declaration, and Lance panics inside the first write.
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
T = "/v1/table/lance_catalog$g$t"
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
        # Table properties the door would keep nowhere: only a create keeps them, on the table's schema metadata.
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
    ],
)
def test_an_edge_path_answers_the_spec_code(client: TestClient, send: Callable[[TestClient], Any], status: int, code: int) -> None:
    response = send(client)

    # A problem body carries the spec's code; an answer that is not one (a door's 200) carries none to compare.
    problem = response.json() if response.headers.get("content-type") == "application/problem+json" else {}
    assert (response.status_code, problem.get("code")) == (status, code), response.text[:500]
    detail = problem.get("detail", "")
    assert "file://" not in detail, "a refusal's detail names the table's storage location"
    assert re.search(r"\.rs:\d+", detail) is None, "a refusal's detail names a Rust source location of Lance's build"


@pytest.mark.parametrize(
    ("send", "names_a_namespace"),
    [
        pytest.param(lambda c: c.post("/v1/table/lance_catalog$g$child/create", content=_rows(), headers=ARROW), True, id="a-namespace-holds-the-id"),
        # The `dir` backend's `namespace_exists` answers present for a table's id too, so a table holder is checked first.
        pytest.param(lambda c: c.post(f"{T}/declare", json={}), False, id="a-table-holds-the-id"),
    ],
)
def test_a_create_at_a_held_id_names_its_holder(client: TestClient, send: Callable[[TestClient], Any], names_a_namespace: bool) -> None:
    response = send(client)

    assert (response.status_code, response.json()["code"]) == (409, 5), response.text
    assert ("a namespace already holds the id" in response.json()["detail"]) is names_a_namespace, response.text


def test_a_querys_probe_range_reaches_the_plan(client: TestClient) -> None:
    """`minimum_nprobes` and `maximum_nprobes` are the spec's (`lance_docs/ns_catalog/spec.yaml` QueryTableRequest), and
    the plan of a query over an IVF index names the range the caller asked for."""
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
    """Both creates find no table at the probe; the winner lands between the loser's probe and its declaration."""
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
    """What pyo3 raises for a Rust panic: a ``PanicException``, which derives from BaseException, not Exception."""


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
    """A first write whose create the catalog settled meanwhile, its lease passed while the declared name resolved, leaves
    the name to the declared table the row now governs: dropping it would leave a governed row with no table, under a
    name every retry is refused."""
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
