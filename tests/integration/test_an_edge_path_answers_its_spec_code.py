"""A caller's mistake gets the spec's error code, and a request the catalog can serve only in part is refused.

A generated Lance client acts on `code`, so a 500 would tell it the server broke, and a 200 would hide the part that was
dropped.
"""

import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance import blob_array, blob_field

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


def _stream(column: str, values: pa.Array) -> bytes:
    return encode_arrow_stream(pa.table({column: values}))


J = "/v1/table/lance_catalog$g$j"
N = "/v1/table/lance_catalog$g$new"
_JSON_ROWS = _stream("data", pa.ExtensionArray.from_storage(pa.json_(pa.string()), pa.array(['{"user": {"name": "Al"}}'])))
_RESERVED = _stream("_rowid", pa.array([1], pa.int64()))
_NULL_IN_AN_EMPTY_STRUCT = _stream("s", pa.array([{}, None], pa.struct([])))
_SORTED_MAP = _stream("m", pa.array([[("a", 1)]], pa.map_(pa.string(), pa.int64(), keys_sorted=True)))
_ONE_NAME_TWICE = encode_arrow_stream(pa.Table.from_arrays([pa.array([1]), pa.array([2])], names=["a", "a"]))
_JSON_PATH = "data['user']['name'] = 'Al'"
_ON_AN_ABSENT_COLUMN = {"structured_query": {"query": {"match": {"terms": "x", "column": "nope"}}}}
_TWO_KINDS = {"match": {"terms": "x", "column": "c"}, "phrase": {"terms": "x", "column": "c"}}
_TWO_TEXT_QUERIES = {"structured_query": {"query": _TWO_KINDS}}
_TWO_TEXT_QUERIES_INSIDE_ONE = {"structured_query": {"query": {"boolean": {"must": [_TWO_KINDS], "should": [], "must_not": []}}}}


@pytest.fixture
def client(real_ns_client: TestClient) -> TestClient:
    """A table `g$t` of three rows with a branch `b`, a table `g$j` with a JSON column, and a child namespace `g$child`."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$g/create", json={}).status_code == 200
    assert real_ns_client.post("/v1/namespace/lance_catalog$g$child/create", json={}).status_code == 200
    assert real_ns_client.post(f"{T}/create", content=_rows(), headers=ARROW).status_code == 200
    assert real_ns_client.post(f"{T}/branches/create", json={"name": "b"}).status_code == 200
    assert real_ns_client.post(f"{J}/create", content=_JSON_ROWS, headers=ARROW).status_code == 200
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
        pytest.param(lambda c: c.post(f"{N}/create", content=_RESERVED, headers=ARROW), 400, 13, id="create-a-reserved-name"),
        pytest.param(lambda c: c.post(f"{T}/create?mode=Overwrite", content=_RESERVED, headers=ARROW), 400, 13, id="overwrite-with-a-reserved-name"),
        pytest.param(lambda c: c.post(f"{N}/create", content=_NULL_IN_AN_EMPTY_STRUCT, headers=ARROW), 400, 13, id="create-an-empty-struct-holding-a-null"),
        pytest.param(lambda c: c.post(f"{N}/create", content=_SORTED_MAP, headers=ARROW), 400, 13, id="create-a-map-with-sorted-keys"),
        pytest.param(lambda c: c.post(f"{T}/create?mode=Overwrite", content=_SORTED_MAP, headers=ARROW), 400, 13, id="overwrite-with-a-map-with-sorted-keys"),
        pytest.param(lambda c: c.post(f"{N}/create", content=_ONE_NAME_TWICE, headers=ARROW), 400, 13, id="create-one-column-twice"),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "m.y", "expression": "id + 1"}]}), 400, 13, id="add-a-column-inside-a-struct"
        ),
        pytest.param(lambda c: c.post(f"{J}/query", json={"k": 1, "vector": _VECTOR, "filter": _JSON_PATH}), 400, 13, id="query-filters-a-json-path"),
        pytest.param(
            lambda c: c.post(f"{J}/query", json={"k": 1, "vector": _VECTOR, "columns": {"column_names": ["data.user.name"]}}),
            400,
            13,
            id="query-selects-a-json-path",
        ),
        pytest.param(
            lambda c: c.post(f"{J}/explain_plan", json={"query": {"k": 1, "vector": _VECTOR, "filter": _JSON_PATH}}), 400, 13, id="explain-filters-a-json-path"
        ),
        pytest.param(lambda c: c.post(f"{J}/count_rows", json={"predicate": _JSON_PATH}), 400, 13, id="count-by-a-json-path"),
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "columns": {"column_names": ["nope"]}}),
            404,
            12,
            id="query-selects-an-absent-column",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "full_text_query": _ON_AN_ABSENT_COLUMN}),
            404,
            12,
            id="query-searches-the-text-of-an-absent-column",
        ),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"predicate": "sum(id) = 1"}), 406, 0, id="count-by-an-aggregate"),
        pytest.param(lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "search_effort": 0.5}), 400, 13, id="query-an-option-no-door-reads"),
        pytest.param(
            lambda c: c.post(f"{T}/explain_plan", json={"query": {"k": 1, "vector": _VECTOR, "search_effort": 0.5}}),
            400,
            13,
            id="explain-an-option-no-door-reads",
        ),
        pytest.param(lambda c: c.post(f"{T}/analyze_plan", json={"k": 1, "vector": _VECTOR, "nope": 1}), 400, 13, id="analyze-an-option-no-door-reads"),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"filter": "id = 1"}), 400, 13, id="count-by-an-option-no-door-reads"),
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "full_text_query": {"string_query": {"query": "x", "index_name": "i"}}}),
            400,
            13,
            id="query-an-option-no-door-reads-inside-the-text-query",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "full_text_query": _TWO_TEXT_QUERIES}), 400, 13, id="query-with-two-text-queries"
        ),
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "full_text_query": _TWO_TEXT_QUERIES_INSIDE_ONE}),
            400,
            13,
            id="query-with-two-text-queries-inside-a-boolean-one",
        ),
        # Both plan doors would answer the plan of a plain scan.
        pytest.param(
            lambda c: c.post(f"{T}/explain_plan", json={"query": {"k": 1, "vector": _VECTOR, "full_text_query": {"string_query": {"query": "x"}}}}),
            406,
            0,
            id="explain-a-text-query",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/analyze_plan", json={"k": 1, "vector": _VECTOR, "full_text_query": {"string_query": {"query": "x"}}}),
            406,
            0,
            id="analyze-a-text-query",
        ),
    ],
)
def test_an_edge_path_answers_the_spec_code(client: TestClient, send: Callable[[TestClient], Any], status: int, code: int) -> None:
    response = send(TestClient(client.app, raise_server_exceptions=False))

    problem = response.json() if response.headers.get("content-type") == "application/problem+json" else {}
    assert (response.status_code, problem.get("code")) == (status, code), response.text[:500]
    detail = problem.get("detail", "")
    assert "file://" not in detail, "a refusal's detail names the table's storage location"
    assert re.search(r"\.rs:\d+", detail) is None, "a refusal's detail names a Rust source location of Lance's build"


K = "/v1/table/lance_catalog$g$k"
_KINDS = pa.table(
    {
        "id": pa.array([1, 2], pa.int64()),
        "txt": ["a", "b"],
        "ts": pa.array([0, 1], pa.timestamp("us")),
        "s": pa.array([{"n": 1}, {"n": 2}]),
        "vec": pa.array([[0.0] * 4, [1.0] * 4], pa.list_(pa.float32(), 4)),
        "tags": [["a"], ["b"]],
    }
).append_column(blob_field("film"), blob_array([b"a", None]))
_NOT_NULL = pa.schema([pa.field("i\nd", pa.int64(), nullable=False)])
_A_NULL = encode_arrow_stream(pa.table([pa.array([None], pa.int64())], schema=_NOT_NULL))
_AN_UNKNOWN_SCHEME = encode_arrow_stream(pa.table({"p": blob_array(["foo://b/x"])}, schema=pa.schema([blob_field("p")])))
_NO_AGGREGATE = "Lance runs no aggregate and no window function here"
_NO_GEOMETRY = "a geometry function was given a value that is no geometry; give it a geometry column, or text such as 'POINT(1 2)'"


def _query(**asked: object) -> Callable[[TestClient], Any]:
    return lambda c: c.post(f"{K}/query", json={"k": 1, "vector": _VECTOR, **asked})


def _query_a_table_whose_versions_are_gone(client: TestClient) -> object:
    location = client.post(f"{K}/describe", json={}).json()["location"]
    shutil.rmtree(Path(location.removeprefix("file://")) / "_versions")
    return _query()(client)


def _merge_a_null(client: TestClient) -> object:
    created = client.post(f"{N}/create", content=encode_arrow_stream(pa.table([pa.array([1], pa.int64())], schema=_NOT_NULL)), headers=ARROW)
    assert created.status_code == 200, created.text
    return client.post(f"{N}/merge_insert?on=i%0Ad&when_not_matched_insert_all=true", content=_A_NULL, headers=ARROW)


@pytest.mark.parametrize(
    ("send", "status", "code", "detail"),
    [
        pytest.param(
            _query(columns={"column_names": ["s.nope"]}), 404, 12, "invalid query columns: the table has no column 's.nope'", id="a-field-the-struct-lacks"
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "s.nope"}}),
            404,
            12,
            "invalid query columns: an expression reads a field that column 's' does not have",
            id="a-field-the-struct-lacks-in-an-expression",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/count_rows", json={"predicate": "`my kol` = 1"}),
            404,
            12,
            "invalid count predicate: the table has no column 'my kol'",
            id="an-absent-column-only-lance-names",
        ),
        pytest.param(
            _query(full_text_query={"structured_query": {"query": {"match": {"terms": "x", "column": "s.no\npe"}}}}),
            404,
            12,
            "invalid query: the table has no column 's.no\\npe'",
            id="a-text-search-in-a-field-the-struct-lacks",
        ),
        pytest.param(_query(filter="_ts = 1"), 404, 12, "invalid query: the table has no column '_ts'", id="an-absent-column-named-like-one-of-lances"),
        pytest.param(
            lambda c: c.post(f"{K}/drop_columns", json={"columns": ["a\nb"]}),
            404,
            12,
            "drop_columns: Column a\nb does not exist in the dataset. Valid fields are id, txt, ts, s, vec, tags, film",
            id="an-absent-column-with-a-line-break-in-its-name",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "cast(txt as int)"}}),
            400,
            13,
            "invalid query: Cannot cast string 'a' to value of Int32 type",
            id="a-value-that-does-not-cast",
        ),
        pytest.param(
            _query(filter="date_trunc('nope', ts) = ts"),
            400,
            13,
            "invalid query: Unsupported date_trunc granularity: 'nope'. "
            "Supported values are: microsecond, millisecond, second, minute, hour, day, week, month, quarter, year",
            id="an-argument-a-function-refuses",
        ),
        pytest.param(
            _query(filter="date_bin(interval '1 month 1 day', ts) = ts"),
            400,
            13,
            "invalid query: This feature is not implemented: DATE_BIN stride does not support combination of month, day and nanosecond intervals",
            id="a-filter-that-fails-with-a-kind-of-its-own",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "txt ~ '('"}]}),
            400,
            13,
            "add_columns: regex parse error:\n    (\n    ^\nerror: unclosed group",
            id="a-pattern-that-is-none",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "length(regexp_replace(txt, concat(txt, '('), 'b'))"}}),
            400,
            13,
            "invalid query: regex parse error:\n    a(\n     ^\nerror: unclosed group",
            id="a-pattern-that-is-none-for-a-rows-value",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "cast(id as decimal(99, 0))"}}),
            400,
            13,
            "invalid query columns: Decimal precision out of range [1, 38]: 99",
            id="a-type-pyarrow-refuses",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/update", json={"updates": [["id", "cast(id as decimal(99, 0))"]]}),
            400,
            13,
            "invalid update expression or predicate: Max precision of a Decimal128 is 38, but got 99",
            id="a-type-arrow-refuses",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "md5(id)"}]}),
            400,
            13,
            "add_columns: Function 'md5' failed to match any signature, errors: Error during planning: Function 'md5' requires String, but received "
            "Int64 (DataType: Int64).,Error during planning: Function 'md5' requires Binary, but received Int64 (DataType: Int64).",
            id="an-argument-lance-calls-an-internal-error",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "split_part(txt, 'a', id - id)"}}),
            400,
            13,
            "invalid query columns: field position must not be zero",
            id="a-rows-value-a-function-does-not-take",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "split_part(txt, 'a', id - id)"}]}),
            400,
            13,
            "add_columns: field position must not be zero",
            id="a-rows-value-for-a-new-column-a-function-does-not-take",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "tags['x']"}]}),
            400,
            13,
            "add_columns: the expression reads a field inside a column that is not a struct; read a value inside a JSON column with a function, "
            "such as json_extract_string(data, '$.user.name') in a filter",
            id="a-field-of-a-list",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/update", json={"updates": [["id", "st_intersects(id, id)"]]}),
            400,
            13,
            f"invalid update expression or predicate: {_NO_GEOMETRY}",
            id="a-geometry-function-over-numbers",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "st_area(txt)"}}),
            400,
            13,
            f"invalid query: {_NO_GEOMETRY}",
            id="a-geometry-function-over-other-text",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "film is not null"}]}),
            406,
            0,
            "add_columns: Lance cannot read a blob column to compute a new one; a query can, so read the values with one and write them with your own client",
            id="a-new-column-computed-from-a-blob",
        ),
        pytest.param(
            _query(columns={"column_aliases": {"x": "*"}}),
            400,
            13,
            "invalid query columns: 'x' stands for '*', which is no expression; send no `columns` to read every column",
            id="an-alias-for-every-column",
        ),
        pytest.param(
            _query(columns={"column_names": ["*"]}),
            400,
            13,
            "invalid query columns: '*' is no column's name; send no `columns` to read every column",
            id="a-star-for-a-columns-name",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/explain_plan", json={"query": {"k": 1, "vector": _VECTOR, "filter": "EXISTS (SELECT 1)"}}),
            400,
            13,
            "invalid query: Expression 'EXISTS (SELECT 1)' is not supported SQL in lance",
            id="sql-that-lance-does-not-plan",
        ),
        pytest.param(
            _query_a_table_whose_versions_are_gone,
            404,
            4,
            "table has no readable dataset at its declared location",
            id="a-table-whose-versions-are-gone",
        ),
        pytest.param(
            _query(filter="id = 'IO {'"),
            400,
            13,
            "invalid query: Error resolving filter expression id = 'IO {': Received literal Utf8(\"IO {\") and could not convert to literal of type 'Int64'",
            id="a-text-that-reads-like-a-fault",
        ),
        pytest.param(
            _query(filter="id = ', /l/rust/lance-file/src/reader.rs:1:2'"),
            400,
            13,
            "invalid query: Error resolving filter expression id = '': Received literal Utf8(\"\") and could not convert to literal of type 'Int64'",
            id="a-text-that-names-a-file-of-lances",
        ),
        pytest.param(
            _query(vector={"single_vector": [0.0] * 3}, vector_column="vec"),
            400,
            13,
            "invalid query: query dim(3) doesn't match the column vec vector dim(4)",
            id="a-vector-of-the-wrong-size",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/add_columns", json={"new_columns": [{"name": "x", "expression": "sum(id)"}]}),
            406,
            0,
            f"add_columns: {_NO_AGGREGATE}",
            id="add-a-column-from-an-aggregate",
        ),
        pytest.param(
            lambda c: c.post(f"{K}/update", json={"updates": [["id", "sum(id)"]]}),
            406,
            0,
            f"invalid update expression or predicate: {_NO_AGGREGATE}",
            id="update-to-an-aggregate",
        ),
        pytest.param(
            lambda c: c.post(f"{N}/create", content=_A_NULL, headers=ARROW),
            400,
            13,
            "Lance does not store these rows: Column 'i\nd' is declared as non-nullable but contains null values",
            id="create-with-a-null-where-none-may-be",
        ),
        pytest.param(
            _merge_a_null,
            400,
            13,
            "invalid merge_insert key, filter or rows: Column 'i\nd' is declared as non-nullable but contains null values",
            id="merge-a-null-where-none-may-be",
        ),
        pytest.param(
            lambda c: c.post(f"{N}/create", content=_stream("", pa.array([1])), headers=ARROW),
            400,
            13,
            "Lance does not store these rows: The top-level column at index 0 has an empty name and cannot be stored in a Lance dataset",
            id="create-a-column-without-a-name",
        ),
        pytest.param(
            lambda c: c.post(f"{N}/create", content=_LIST_VIEW, headers=ARROW),
            400,
            13,
            "Lance does not store these rows: Unsupported data type: ListView",
            id="create-a-type-lance-does-not-store",
        ),
        pytest.param(
            lambda c: c.post(f"{N}/create", content=_AN_UNKNOWN_SCHEME, headers=ARROW),
            400,
            13,
            "Lance does not store these rows: Unknown scheme: foo",
            id="create-a-blob-at-a-scheme-no-store-has",
        ),
    ],
)
def test_a_refusal_says_what_the_caller_can_change(client: TestClient, send: Callable[[TestClient], Any], status: int, code: int, detail: str) -> None:
    """Lance's own text can hold Rust types and the paths of the machine that built it, and can name another column."""
    assert client.post(f"{K}/create", content=encode_arrow_stream(_KINDS), headers=ARROW).status_code == 200

    response = send(TestClient(client.app, raise_server_exceptions=False))

    problem = response.json()
    assert (response.status_code, problem["code"], problem["detail"]) == (status, code, detail)


_DEEP = "[" * 100_000


@pytest.mark.parametrize(
    ("send", "refusal"),
    [
        pytest.param(
            lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "filter": "any_element(tags, 'a" + " OR a" * 5_000 + "')"}),
            "filter holds 5000 operators",
            id="a-predicate-in-a-text",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/explain_plan", json={"query": {"k": 1, "vector": _VECTOR, "filter": f"arrow_cast(id, '{'List(' * 100_000}') = 1"}}),
            "query.filter holds a text that nests brackets",
            id="a-type-name",
        ),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"predicate": f"json_exists(id, '{_DEEP}')"}), "predicate holds a text", id="a-json-path"),
        pytest.param(lambda c: c.post(f"{T}/delete", json={"predicate": f"id = '{_DEEP}'"}), "predicate holds a text", id="a-delete"),
        pytest.param(
            lambda c: c.post(f"{T}/add_columns", json={"new_columns": [{"name": "x", "expression": "repeat('x', 1000000000)"}]}),
            "new_columns brings what the request builds",
            id="a-column-of-any-size",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/update", json={"predicate": "repeat('x', 40000) = 'a'", "updates": [["id", "length(repeat('x', 40000))"]]}),
            "updates brings what the request builds for each row to 80256 bytes",
            id="an-update-and-its-predicate-together",
        ),
        pytest.param(
            lambda c: c.post(f"{T}/count_rows", json={"predicate": "id IN (" + "1," * 1_000_000 + "1)"}), "predicate holds 2000009 characters", id="a-long-list"
        ),
        pytest.param(lambda c: c.post(f"{T}/delete", json={"predicate": "id = 1" + " " * 8_000_000}), "predicate holds 8000006 characters", id="spaces"),
        pytest.param(
            lambda c: c.post(f"{T}/update", json={"updates": [["id", "length(repeat(md5(''), 1000000000))"]]}),
            "updates brings what the request builds for each row to 128000000128 bytes",
            id="a-hash-repeated",
        ),
        pytest.param(
            lambda c: c.post(
                f"{T}/add_columns",
                json={"new_columns": [{"name": "x", "expression": "arrow_cast(null, 'FixedSizeList(100000000, Decimal128(1, 0))')"}]},
            ),
            "new_columns brings what the request builds for each row to 1600000128 bytes",
            id="a-null-of-any-width",
        ),
        pytest.param(
            lambda c: c.post(
                f"{T}/merge_insert",
                params={"on": "id", "when_matched_update_all": True, "when_matched_update_all_filt": "repeat(md5(''), 1000000000) = 'a'"},
                content=_rows(),
                headers=ARROW,
            ),
            "when_matched_update_all_filt brings what the request builds",
            id="a-merge-on-matched-rows",
        ),
        pytest.param(
            lambda c: c.post(
                f"{T}/merge_insert",
                params={
                    "on": "id",
                    "when_not_matched_by_source_delete": True,
                    "when_not_matched_by_source_delete_filt": "repeat(arrow_typeof(id), 8000) = 'a'",
                },
                content=_rows(),
                headers=ARROW,
            ),
            "when_not_matched_by_source_delete_filt calls arrow_typeof()",
            id="a-merge-that-deletes",
        ),
        pytest.param(
            lambda c: c.post(f"{J}/update", json={"updates": [["data", f"'{'[' * 200}{']' * 200}'"]]}), "'data' to a value that is not JSON", id="a-json-text"
        ),
        pytest.param(
            lambda c: c.post(f"{J}/update", json={"updates": [["`data`", "repeat('[', 40000)"]]}),
            "updates computes a value for column",
            id="a-computed-json-text",
        ),
    ],
)
def test_an_expression_that_would_end_the_process_is_refused_and_the_table_still_answers(
    client: TestClient, send: Callable[[TestClient], Any], refusal: str
) -> None:
    response = send(TestClient(client.app, raise_server_exceptions=False))

    assert response.status_code == 400, response.text[:500]
    assert response.json()["code"] == 13
    assert refusal in response.json()["detail"]
    assert client.post(f"{T}/count_rows", json={}).json() == 3
    for value in ("""'{"user": null}'""", "data", "null"):
        assert client.post(f"{J}/update", json={"updates": [["data", value]]}).json()["updated_rows"] == 1


_LONG = "=>" * 10_000
_LONG_KEY = encode_arrow_stream(
    pa.table([pa.array([_LONG])], schema=pa.schema([pa.field("key", pa.string(), nullable=False, metadata={"lance-schema:unenforced-primary-key": "true"})]))
)


def _insert_a_held_key(client: TestClient) -> object:
    assert client.post(f"{N}/create", content=_LONG_KEY, headers=ARROW).status_code == 200
    return client.post(f"{N}/insert", content=_LONG_KEY, headers=ARROW)


@pytest.mark.parametrize(
    "send",
    [
        pytest.param(lambda c: c.post(f"{T}/query", json={"k": 1, "vector": _VECTOR, "filter": f"id IN ('{_LONG}')"}), id="in-a-filter"),
        pytest.param(lambda c: c.post(f"{T}/count_rows", json={"predicate": f"repeat({'x' * 20_000}, 1025) = 'a'"}), id="in-a-column-name"),
        pytest.param(_insert_a_held_key, id="in-a-key-the-table-holds"),
    ],
)
def test_a_refusal_does_not_repeat_a_long_text(client: TestClient, send: Callable[[TestClient], Any]) -> None:
    """Lance repeats the caller's text whole, and reading it all would hold up every other request."""
    response = send(TestClient(client.app, raise_server_exceptions=False))

    assert response.status_code == 400, response.text[:500]
    assert len(response.json()["detail"]) < 4_000


def _nothing_but_zeros(table: Path) -> None:
    for data_file in (table / "data").iterdir():
        data_file.write_bytes(b"\0" * data_file.stat().st_size)


def _another_footer(table: Path) -> None:
    """The file still says that it is one of Lance's, so Lance calls what the footer points at invalid input."""
    for data_file in (table / "data").iterdir():
        held = bytearray(data_file.read_bytes())
        held[len(held) // 2 : -40] = b"\xfe" * (len(held) - 40 - len(held) // 2)
        data_file.write_bytes(held)


def _another_deletion_file(table: Path) -> None:
    """Lance calls this a parser error, as it does a value that an expression cannot read."""
    for deletion_file in (table / "_deletions").iterdir():
        deletion_file.write_bytes(b"x" * deletion_file.stat().st_size)


def _another_bit_width(table: Path) -> None:
    """Lance calls the width that its decoder cannot unpack invalid input."""
    for data_file in (table / "data").iterdir():
        held = bytearray(data_file.read_bytes())
        held[-83] = 0x7F
        data_file.write_bytes(held)


@pytest.mark.parametrize(
    ("damage", "door"),
    [
        pytest.param(_nothing_but_zeros, "query", id="no-lance-file-to-a-query"),
        pytest.param(_nothing_but_zeros, "count_rows", id="no-lance-file-to-a-count"),
        pytest.param(_nothing_but_zeros, "delete", id="no-lance-file-to-a-delete"),
        pytest.param(_another_footer, "query", id="a-footer-that-points-nowhere"),
        pytest.param(_another_bit_width, "query", id="a-page-that-does-not-decode"),
        pytest.param(_another_deletion_file, "query", id="a-deletion-file"),
        pytest.param(_another_deletion_file, "analyze_plan", id="a-deletion-file-to-a-plan"),
    ],
)
def test_a_damaged_file_is_not_the_callers_mistake(client: TestClient, tmp_path: Path, damage: Callable[[Path], None], door: str) -> None:
    """Lance calls each of these what it calls a caller's mistake."""
    location = tmp_path / "damaged"
    rows = pa.table({"id": pa.array(range(300), pa.int64())})
    lance.write_dataset(rows, location, data_storage_version="2.2", enable_stable_row_ids=True).delete("id = 7")  # noqa: TID251
    assert client.post("/v1/table/lance_catalog$g$damaged/register", json={"location": "damaged"}).status_code == 200
    damage(location)
    body = {"predicate": "id > 0"} if door in ("count_rows", "delete") else {"k": 1, "vector": _VECTOR, "filter": "id > 0"}

    response = TestClient(client.app, raise_server_exceptions=False).post(f"/v1/table/lance_catalog$g$damaged/{door}", json=body)

    assert (response.status_code, response.json()["code"]) == (500, 18), response.text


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
