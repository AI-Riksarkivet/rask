"""A caller's mistake in a column change is answered with the spec's own error and a text that names what was wrong.

Lance reports such mistakes with different exceptions and texts, which the catalog has to recognise. A new pylance that
words one differently turns a test here red.
"""

import httpx2
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
#: Lance ends its messages with a path in its own Rust source, which must not reach a caller.
RUST_PATH_FRAGMENT = ".rs:"


@pytest.fixture
def table(real_ns_client: TestClient) -> TestClient:
    """A client with the table `c1$t` of two columns, `id: int64` and `v: string`."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$c1/create", json={}).status_code == 200
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64()), "v": ["a", "b", "c"]})
    created = real_ns_client.post("/v1/table/lance_catalog$c1$t/create?mode=overwrite", content=encode_arrow_stream(rows), headers=ARROW)
    assert created.status_code == 200, created.text
    return real_ns_client


def _problem(response: httpx2.Response) -> dict[str, object]:
    """The body of the answer, which must be an RFC 9457 problem."""
    body = response.json()
    assert response.headers["content-type"].startswith("application/problem+json"), body
    assert set(body) >= {"type", "title", "status", "detail", "code"}, body
    return body


def test_add_columns_with_an_unknown_field_in_the_expression_is_a_400(table: TestClient) -> None:
    """It is 400 and not 404: the caller names no column to change, only one inside an expression."""
    r = table.post("/v1/table/lance_catalog$c1$t/add_columns", json={"new_columns": [{"name": "x", "expression": "nosuchcol + 1"}]})
    assert r.status_code == 400, r.text
    body = _problem(r)
    assert body["code"] == 13, body  # INVALID_INPUT
    detail = str(body["detail"])
    assert "nosuchcol" in detail, detail
    assert "Valid fields are" in detail, detail
    assert RUST_PATH_FRAGMENT not in detail, detail


def test_add_columns_with_a_name_the_table_already_has_is_a_400(table: TestClient) -> None:
    r = table.post("/v1/table/lance_catalog$c1$t/add_columns", json={"new_columns": [{"name": "id", "expression": "id + 1"}]})
    assert r.status_code == 400, r.text
    body = _problem(r)
    assert body["code"] == 13, body
    assert "already exists" in str(body["detail"]), body


def test_drop_columns_of_a_missing_column_is_a_404_column_not_found(table: TestClient) -> None:
    r = table.post("/v1/table/lance_catalog$c1$t/drop_columns", json={"columns": ["nope"]})
    assert r.status_code == 404, r.text
    body = _problem(r)
    assert body["code"] == 12, body  # TABLE_COLUMN_NOT_FOUND
    detail = str(body["detail"])
    assert "nope" in detail, detail
    # Lance's own message does not say which columns exist, so the catalog adds them.
    assert "id" in detail and "v" in detail, detail


def test_dropping_every_column_is_a_400(table: TestClient) -> None:
    """Lance keeps no table without columns."""
    r = table.post("/v1/table/lance_catalog$c1$t/drop_columns", json={"columns": ["id", "v"]})
    assert r.status_code == 400, r.text
    assert _problem(r)["code"] == 13


def test_renaming_a_missing_column_is_a_404_column_not_found(table: TestClient) -> None:
    """Lance raises another exception here than for a drop, and the caller must get the same code for both."""
    r = table.post("/v1/table/lance_catalog$c1$t/alter_columns", json={"alterations": [{"path": "nope", "rename": "x"}]})
    assert r.status_code == 404, r.text
    body = _problem(r)
    assert body["code"] == 12, body
    assert "nope" in str(body["detail"]), body


def test_an_impossible_cast_is_a_400_that_names_the_cast(table: TestClient) -> None:
    """The message names both types, so the caller can choose another."""
    r = table.post("/v1/table/lance_catalog$c1$t/alter_columns", json={"alterations": [{"path": "id", "data_type": {"type": "utf8"}}]})
    assert r.status_code == 400, r.text
    body = _problem(r)
    assert body["code"] == 13, body
    detail = str(body["detail"])
    assert "Int64" in detail and "Utf8" in detail, detail
    assert RUST_PATH_FRAGMENT not in detail, detail


@pytest.mark.parametrize(
    "data_type",
    [
        pytest.param({"type": "decimal128", "length": 39_000}, id="a-precision-past-38"),
        pytest.param({"type": "decimal256", "length": 77_000}, id="a-precision-past-76"),
        pytest.param({"type": "fixed_size_binary", "length": 2**31}, id="a-width-past-an-i32"),
        pytest.param({"type": "fixed_size_binary", "length": -1}, id="a-width-pyarrow-reads-as-no-width"),
        pytest.param({"type": "fixed_size_list", "length": 2**31, "fields": [{"name": "item", "type": {"type": "int8"}}]}, id="a-list-size-past-an-i32"),
        pytest.param({"type": "timestamp:us:Not/AZone"}, id="a-zone-that-does-not-exist"),
    ],
)
def test_a_type_of_no_size_or_zone_arrow_has_is_a_400(table: TestClient, data_type: dict[str, object]) -> None:
    added = table.post("/v1/table/lance_catalog$c1$t/add_columns", json={"new_columns": [{"name": "at", "expression": "cast('2026-01-01' as timestamp)"}]})
    assert added.status_code == 200, added.text
    r = table.post("/v1/table/lance_catalog$c1$t/alter_columns", json={"alterations": [{"path": "at", "data_type": data_type}]})
    assert (r.status_code, r.json().get("code")) == (400, 13), r.text
    assert any(named in r.json()["detail"] for named in ("no column type is spelled", "Invalid timezone")), r.text


def test_an_update_naming_one_column_twice_is_a_400(table: TestClient) -> None:
    """Lance takes the updates as a mapping, which would silently keep only the last one."""
    r = table.post("/v1/table/lance_catalog$c1$t/update", json={"updates": [["v", "'x'"], ["v", "'y'"]]})
    assert r.status_code == 400, r.text
    assert _problem(r)["code"] == 13
    assert "names each column once, but names ['v'] more than once" in str(_problem(r)["detail"]), r.text


def test_field_metadata_on_an_unknown_path_is_a_404_column_not_found(table: TestClient) -> None:
    """Lance's own message lists the fields that exist, so the catalog must not add them again."""
    r = table.post("/v1/table/lance_catalog$c1$t/update_field_metadata", json={"updates": [{"path": "nope", "metadata": {"a": "b"}}]})
    assert r.status_code == 404, r.text
    body = _problem(r)
    assert body["code"] == 12, body
    detail = str(body["detail"])
    assert "nope" in detail, detail
    assert detail.count("id") == 1, detail


def test_backfill_tells_the_caller_what_is_unsupported(table: TestClient) -> None:
    """The backend cannot backfill. That is 406 with the reason, and no server fault, whose text would be hidden."""
    r = table.post("/v1/table/lance_catalog$c1$t/backfill_column", json={"column": "id"})
    assert r.status_code == 406, r.text
    body = _problem(r)
    assert body["code"] == 0, body  # UNSUPPORTED
    detail = str(body["detail"])
    assert detail != "Internal Server Error", body
    assert "backfill" in detail.lower(), detail
    assert body["error"] == detail, body  # the spec's own field for the text
