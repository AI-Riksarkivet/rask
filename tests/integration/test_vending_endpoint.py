"""What the credentials door of a table answers when it gives no credential."""

import socket
from collections.abc import Callable
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from lance_namespace import DescribeTableResponse

from catalog.api.dependencies import get_vendor
from catalog.core.config import get_settings
from tests.app_state import app_of
from tests.vendor_double import RecordingVendor


def test_mode_b_returns_server_mediated(client: TestClient, claim_described: Callable[[str], str]) -> None:
    # By default the catalog gives no credentials, and clients read and write through it.
    claim_described("lance_catalog$db$t")
    resp = client.post("/management/v1/table/lance_catalog$db$t/credentials")
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "server_mediated"
    assert "credentials" not in body
    # The one address the catalog knows here is its own, which a client may not reach.
    assert "storage_options" not in client.post("/v1/table/lance_catalog$db$t/describe", json={}).json()


def test_a_vend_whose_store_does_not_answer_the_open_is_refused_unavailable(
    client: TestClient, fake_ns: MagicMock, claim_described: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog opens the table before it gives a credential, and cannot judge one it could not open.

    Nothing listens at the store's address here. pylance retries that for a few seconds, which makes the test slow.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("LANCE_S3_ENDPOINT", f"http://127.0.0.1:{port}")
    get_settings.cache_clear()
    fake_ns.describe_table.return_value = DescribeTableResponse(location="s3://lance-catalog/db$t")
    claim_described("lance_catalog$db$t")
    vendor = RecordingVendor()
    app_of(client).dependency_overrides[get_vendor] = lambda: vendor
    resp = client.post("/management/v1/table/lance_catalog$db$t/credentials")

    assert (resp.status_code, resp.headers["content-type"], resp.json().get("code")) == (503, "application/problem+json", 17), resp.text
    assert vendor.calls == []


def test_invalid_tier_is_rejected(client: TestClient) -> None:
    assert client.post("/management/v1/table/lance_catalog$db$t/credentials?tier=admin").status_code == 400
