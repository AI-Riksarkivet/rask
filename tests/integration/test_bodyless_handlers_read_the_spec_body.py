"""The spec has clients send the version, branch, page size and id of these calls in the JSON body, so the doors read them.

A field dropped unread would give an answer about the latest version, or about main, with no error to say so. An id in
the body that differs from the one in the path is refused.
"""

from typing import Any
from unittest.mock import MagicMock

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import (
    DescribeTransactionResponse,
    ListTableIndicesResponse,
)

from catalog.api.pagination import MAX_LIST_LIMIT
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


def _sent(mock: MagicMock) -> Any:
    """The request the door handed the backend."""
    return mock.call_args[0][0]


def test_describe_transaction_reconciles_a_body_id(client: TestClient, fake_ns: MagicMock) -> None:
    fake_ns.describe_transaction.return_value = DescribeTransactionResponse(status="open")
    assert client.post("/v1/transaction/db$t$tx1/describe", json={"id": ["db", "t", "tx1"]}).status_code == 200
    assert _sent(fake_ns.describe_transaction).id == ["db", "t", "tx1"]


def test_table_exists_honours_a_body_version(client: TestClient, fake_ns: MagicMock) -> None:
    """The caller asks whether the table has that version."""
    client.post("/v1/table/lance_catalog$db$t/exists", json={"version": 3})
    assert _sent(fake_ns.table_exists).version == 3, "the body's version was dropped, so the answer is about the latest version"


@pytest.mark.parametrize(
    ("asked", "paged_at"),
    [
        pytest.param(1, 1, id="within-the-cap"),
        # The backend pages at the limit it is given and answers a token for the rest, so a lower limit loses nothing.
        pytest.param(5 * MAX_LIST_LIMIT, MAX_LIST_LIMIT, id="past-the-cap"),
    ],
)
def test_list_table_indices_honours_body_paging(client: TestClient, fake_ns: MagicMock, asked: int, paged_at: int) -> None:
    fake_ns.list_table_indices.return_value = ListTableIndicesResponse(indexes=[])
    assert client.post("/v1/table/lance_catalog$db$t/index/list", json={"limit": asked, "page_token": "p2"}).status_code == 200
    sent = _sent(fake_ns.list_table_indices)
    assert (sent.limit, sent.page_token) == (paged_at, "p2"), "the body's paging did not reach the backend as the door pages"


def test_list_table_indices_refuses_a_body_limit_of_zero(client: TestClient, fake_ns: MagicMock) -> None:
    resp = client.post("/v1/table/lance_catalog$db$t/index/list", json={"limit": 0})
    assert (resp.status_code, resp.json()["code"]) == (400, 13), resp.text
    fake_ns.list_table_indices.assert_not_called()


@pytest.mark.parametrize(
    ("path", "backend"),
    [
        pytest.param("index/list", "list_table_indices", id="list-indices"),
        pytest.param("index/i1/stats", "describe_table_index_stats", id="index-stats"),
        pytest.param("index/i1/drop", None, id="drop-index"),
        pytest.param("stats", "get_table_stats", id="table-stats"),
    ],
)
def test_a_door_that_reads_only_main_refuses_a_branch_in_its_body(client: TestClient, fake_ns: MagicMock, path: str, backend: str | None) -> None:
    """An answer about main would look like an answer about the branch."""
    resp = client.post(f"/v1/table/lance_catalog$db$t/{path}", json={"branch": "work"})

    assert (resp.status_code, resp.json()["code"]) == (406, 0), resp.text
    if backend is not None:
        getattr(fake_ns, backend).assert_not_called()


def test_drop_table_index_drops_the_index_its_path_names(real_ns_client: TestClient) -> None:
    """pylance refuses a second vector index of the same name, so dropping one is the first step of repairing it."""
    assert real_ns_client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    created = real_ns_client.post(
        "/v1/table/lance_catalog$db$t/create", content=encode_arrow_stream(pa.table({"id": pa.array([1, 2, 3], pa.int64())})), headers=_ARROW
    )
    assert created.status_code == 200, created.text
    location = real_ns_client.post("/v1/table/lance_catalog$db$t/describe", json={}).json()["location"]
    lance.dataset(location).create_scalar_index("id", "BTREE", name="id_idx")

    resp = real_ns_client.post("/v1/table/lance_catalog$db$t/index/id_idx/drop", json={})

    assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:200]}"
    dropped = lance.dataset(location)
    assert [index.name for index in dropped.describe_indices()] == []
    committed = dropped.read_transaction(dropped.version)
    stamped = dict(committed.transaction_properties or {}) if committed is not None else {}
    assert {key: value for key, value in stamped.items() if key != "rask.traceparent"} == {"rask.operation": "drop_index"}


_ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}


@pytest.mark.parametrize(
    ("path", "body", "backend"),
    [
        # A namespace door reads the namespace before the body, so its backend call happens either way.
        pytest.param("/v1/namespace/lance_catalog$db/describe", {"id": ["other"]}, None, id="describe-namespace"),
        pytest.param("/v1/namespace/lance_catalog$db/exists", {"id": ["other"]}, "namespace_exists", id="namespace-exists"),
        pytest.param("/v1/transaction/db$t$tx1/describe", {"id": ["db", "t", "other"]}, "describe_transaction", id="describe-transaction"),
        pytest.param("/v1/table/lance_catalog$db$t/deregister", {"id": ["db", "other"]}, "deregister_table", id="deregister"),
        # Only the form that wraps the metadata carries an id. In a flat body, "id" is a metadata key like any other. The
        # door writes the table itself, so there is no backend call to look for.
        pytest.param(
            "/v1/table/lance_catalog$db1$users/schema_metadata/update",
            {"id": ["db1", "other"], "metadata": {"owner": "alice"}},
            None,
            id="schema-metadata-envelope",
        ),
        # The index's name is in both the path and the body too.
        pytest.param("/v1/table/lance_catalog$db$t/index/vec_idx/drop", {"id": ["db", "other"]}, None, id="drop-index"),
        pytest.param("/v1/table/lance_catalog$db$t/index/vec_idx/drop", {"index_name": "other_idx"}, None, id="drop-index-naming-another-index"),
        pytest.param(
            "/v1/table/lance_catalog$db$t/index/vec_idx/stats", {"index_name": "other_idx"}, "describe_table_index_stats", id="index-stats-naming-another-index"
        ),
        pytest.param("/v1/table/lance_catalog$db$t/create_index", {"id": ["db", "other"], "column": "v", "index_type": "BTREE"}, None, id="create-index"),
    ],
)
def test_a_door_refuses_a_body_contradicting_its_path(client: TestClient, fake_ns: MagicMock, path: str, body: dict[str, Any], backend: str | None) -> None:
    resp = client.post(path, json=body)
    assert (resp.status_code, resp.json()["code"]) == (400, 13), resp.text
    if backend is not None:
        getattr(fake_ns, backend).assert_not_called()
