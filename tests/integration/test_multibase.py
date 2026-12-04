"""#3-B — the multi-base data-base ALLOWLIST gate over the create endpoint (integration).

Reuses the shared ``client`` fixture (mocked namespace backend) and stubs ``tables.creation.create_table`` so no
real Lance write happens — the point is the governance decision: an off-allowlist ``data_base`` is a 400
BEFORE any write; an on-allowlist one is threaded through to the write path.
"""

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from lance_namespace import CreateTableResponse

from catalog.api.dependencies import request_settings
from catalog.core.config import Settings
from catalog.services.tables import creation
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import catalog_settings
from tests.governed_catalog import ROWS
from tests.postgres_server import PostgresDatabase


def _settings() -> Settings:
    return catalog_settings(multibase_data_bases="s3://ok-bucket")


def _stub_create(calls: list[dict[str, Any]], database_url: str) -> Any:
    """A tables.creation.create_table stub that records its kwargs (so no real Lance write happens).

    It holds the location it answers with in a row under a minted uuid, as the real create does before it writes: the
    create door seeds the table's grants on the uuid that row records (ADR 0173 §6).
    """

    def fake(*_a: Any, **k: Any) -> creation.CreatedTable:
        calls.append(k)
        seeding.put_table(database_url, str(uuid4()), name="lance_catalog$db$t", location="s3://x")
        return creation.CreatedTable(response=CreateTableResponse(location="s3://x", version=1), committed=True)

    return fake


def test_on_allowlist_data_base_threaded_through(client: TestClient, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    app_of(client).dependency_overrides[request_settings] = _settings
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(creation, "create_table", _stub_create(calls, catalog_database.url))
    r = client.post(
        "/v1/table/lance_catalog$db$t/create?data_base=s3://ok-bucket",
        content=ROWS,
        headers={"content-type": ARROW_STREAM_MEDIA_TYPE},
    )
    assert r.status_code == 200, r.text
    assert calls and calls[0]["data_bases"] == ["s3://ok-bucket"]
