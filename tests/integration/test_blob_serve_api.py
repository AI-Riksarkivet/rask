"""`GET /management/v1/table/{id}/blobs` serves one blob over HTTP, whole or as a byte range."""

from collections.abc import Iterator
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance import blob_array, blob_field
from lance_namespace import CreateNamespaceRequest, DescribeTableRequest, connect

from lakehouse.storage.options import StorageOptions
from tests.app_state import app_of


def _blob_table(payloads: list[bytes | None]) -> pa.Table:
    schema = pa.schema([pa.field("id", pa.int64()), blob_field("payload"), pa.field("src", pa.string())])
    return pa.table(
        {"id": list(range(len(payloads))), "payload": blob_array(payloads), "src": ["cam"] * len(payloads)},
        schema=schema,
    )


@pytest.fixture
def blob_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A client whose table `clips` holds four blobs: `hello-world`, 100 times `X`, an empty one and a null."""
    monkeypatch.setenv("LANCE_REST_IMPL", "dir")
    monkeypatch.setenv("LANCE_REST_ROOT", str(tmp_path))
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "test")

    from catalog.core.config import get_settings

    get_settings.cache_clear()

    from catalog.api.dependencies import get_namespace, get_storage_options
    from catalog.main import app
    from catalog.services.tables.creation import create_table
    from catalog.services.warehouses import ensure_catalog_row

    ns = connect("dir", {"root": str(tmp_path)})
    ensure_catalog_row(ns, "lance_catalog")
    ns.create_namespace(CreateNamespaceRequest(id=["lance_catalog", "db"]))
    create_table(
        ns,
        StorageOptions(),
        ["lance_catalog", "db", "clips"],
        table=_blob_table([b"hello-world", b"X" * 100, b"", None]),
        root=str(tmp_path),
        mode="create",
    )

    app.dependency_overrides[get_namespace] = lambda: ns
    app.dependency_overrides[get_storage_options] = lambda: StorageOptions()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_get_blob_full_200(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0})
    assert resp.status_code == 200
    assert resp.content == b"hello-world"
    assert resp.headers["content-type"] == "application/octet-stream"
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["content-length"] == "11"
    assert resp.headers["etag"] == '"1-payload-0"'  # a strong ETag, so a download can be resumed
    assert "content-range" not in resp.headers


@pytest.mark.parametrize(
    ("asked", "body", "content_range"),
    [
        pytest.param("bytes=0-3", b"hell", "bytes 0-3/11", id="first-to-last"),
        pytest.param("bytes=6-", b"world", "bytes 6-10/11", id="open-ended"),
        pytest.param("bytes=6-9999", b"world", "bytes 6-10/11", id="last-past-the-payload"),
        pytest.param("bytes=-5", b"world", "bytes 6-10/11", id="suffix"),
        pytest.param("bytes=-500", b"hello-world", "bytes 0-10/11", id="suffix-longer-than-the-payload"),
    ],
)
def test_a_satisfiable_range_is_answered_206_with_the_window_it_serves(blob_client: TestClient, asked: str, body: bytes, content_range: str) -> None:
    """A range past the end of the blob is cut to fit (RFC 9110 §14.1.2). Lance refuses to read one as asked."""
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0}, headers={"Range": asked})

    assert (resp.status_code, resp.content, resp.headers["content-range"], resp.headers["accept-ranges"]) == (206, body, content_range, "bytes")


def test_get_blob_unsatisfiable_range_416(blob_client: TestClient) -> None:
    resp = blob_client.get(
        "/management/v1/table/lance_catalog$db$clips/blobs",
        params={"column": "payload", "row": 0},
        headers={"Range": "bytes=999-"},
    )
    assert resp.status_code == 416
    assert resp.headers["content-range"] == "bytes */11"
    assert resp.content == b""


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param("bytes=0-3,6-9", id="several-ranges"),
        pytest.param("bytes=-", id="empty-on-both-sides"),
        pytest.param("bytes=5-2", id="last-before-first"),
    ],
)
def test_a_range_the_door_does_not_serve_is_ignored(blob_client: TestClient, asked: str) -> None:
    """HTTP lets a server ignore a range that is invalid or that it does not support (RFC 9110 §14.2)."""
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0}, headers={"Range": asked})

    assert (resp.status_code, resp.content) == (200, b"hello-world")


def test_get_blob_non_blob_column_400(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "src", "row": 0})
    assert resp.status_code == 400
    assert "not a blob column" in resp.json()["detail"]


def test_get_blob_unknown_column_404(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "nope", "row": 0})
    assert resp.status_code == 404
    assert resp.json()["title"] == "TableColumnNotFoundError"


def test_get_blob_row_out_of_range_400(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 99})
    assert resp.status_code == 400
    assert "out of range" in resp.json()["detail"]


def test_get_blob_missing_table_404(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$ghost/blobs", params={"column": "payload", "row": 0})
    assert resp.status_code == 404


def test_get_blob_negative_row_400(blob_client: TestClient) -> None:
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": -1})
    assert resp.status_code == 400


def test_get_blob_zero_length_payload_200_empty(blob_client: TestClient) -> None:
    # No range can be served from an empty blob.
    resp = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 2})
    assert resp.status_code == 200
    assert resp.content == b""
    assert resp.headers["content-length"] == "0"

    for asked in ("bytes=0-3", "bytes=-5"):
        ranged = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 2}, headers={"Range": asked})
        assert (ranged.status_code, ranged.headers.get("content-range")) == (416, "bytes */0"), asked


def test_get_blob_null_payload_204_no_content(blob_client: TestClient) -> None:
    """A 200 with no bytes would say the blob is there and empty."""
    plain = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 3})
    ranged = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 3}, headers={"Range": "bytes=0-3"})

    for resp in (plain, ranged):
        assert (resp.status_code, resp.content, resp.headers["etag"], "content-length" in resp.headers) == (204, b"", '"1-payload-3"', False)


def test_get_blob_version_param_over_http(blob_client: TestClient) -> None:
    # After an overwrite, version 1 still holds the first bytes.
    from catalog.api.dependencies import get_namespace

    ns = app_of(blob_client).dependency_overrides[get_namespace]()
    location = ns.describe_table(DescribeTableRequest(id=["lance_catalog", "db", "clips"])).location
    lance.write_dataset(_blob_table([b"replacement"]), location, mode="overwrite")

    head = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0})
    assert head.status_code == 200 and head.content == b"replacement"

    pinned = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0, "version": 1})
    assert pinned.status_code == 200
    assert pinned.content == b"hello-world"
    assert pinned.headers["etag"] == '"1-payload-0"'

    missing = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0, "version": 999})
    assert missing.status_code == 404
    assert missing.json()["title"] == "TableVersionNotFoundError"

    zero = blob_client.get("/management/v1/table/lance_catalog$db$clips/blobs", params={"column": "payload", "row": 0, "version": 0})
    assert zero.status_code == 400


def test_get_blob_if_range_downgrades_stale_resume_to_200(blob_client: TestClient) -> None:
    # A client that resumes a download of a blob that has changed must get the whole new one (RFC 9110 §13.1.5), or it
    # would join the bytes of two blobs.
    stale = blob_client.get(
        "/management/v1/table/lance_catalog$db$clips/blobs",
        params={"column": "payload", "row": 0},
        headers={"Range": "bytes=6-", "If-Range": '"999-payload-0"'},
    )
    assert stale.status_code == 200
    assert stale.content == b"hello-world"

    fresh = blob_client.get(
        "/management/v1/table/lance_catalog$db$clips/blobs",
        params={"column": "payload", "row": 0},
        headers={"Range": "bytes=6-", "If-Range": '"1-payload-0"'},
    )
    assert fresh.status_code == 206
    assert fresh.content == b"world"
