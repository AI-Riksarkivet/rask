"""The list of open erasures shows a caller only the tables they may maintain.

An entry names the table and the person who asked for the erasure, so it is not for everybody.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openfga_sdk.client.models import ClientBatchCheckRequest, ClientBatchCheckResponse

from catalog.api.dependencies import request_settings
from catalog.core.config import Settings
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import governed_settings
from tests.governed_catalog import GovernedCatalog
from tests.integration.openfga_grants import Grants, act_as
from tests.postgres_server import PostgresDatabase


AUTH = {"Authorization": "Bearer t"}


def _governed(client: TestClient, tmp_path: Path) -> tuple[Settings, Grants]:
    """Turn sign-in and authorization on, with an in-memory stand-in for OpenFGA that allows the grants it is given."""
    settings = governed_settings(root=str(tmp_path))
    app_of(client).dependency_overrides[request_settings] = lambda: settings
    app_of(client).state.oidc = MagicMock()
    grants = Grants()
    app_of(client).state.fga = grants
    return settings, grants


def _obligation(table: str, tmp_path: Path, *, deadline: datetime, database_url: str, obligation_id: str | None = None) -> str:
    """Write the row of `table` and an open erasure on it. Returns the table's uuid."""
    table_uuid, location = str(uuid4()), f"{tmp_path}/{uuid4()}"
    seeding.put_table(database_url, table_uuid, name=table, location=location)
    seeding.put_erasure_obligation(database_url, obligation_id or uuid4().hex, table_uuid=table_uuid, table_name=table, location=location, deadline=deadline)
    return table_uuid


def test_a_caller_sees_only_the_obligations_it_maintains(governed_catalog: GovernedCatalog, tmp_path: Path, catalog_database: PostgresDatabase) -> None:
    deadline = datetime.now(UTC) + timedelta(days=30)
    mine, _theirs = (_obligation(table, tmp_path, deadline=deadline, database_url=catalog_database.url) for table in ("acme$mine", "acme$theirs"))
    governed_catalog.store.write((governed_catalog.person("alice"), "maintainer", f"table:{mine}"))

    listed = governed_catalog.client.get("/management/v1/erasures", headers=governed_catalog.bearer("alice"))

    assert listed.status_code == 200, listed.text
    assert [(entry["table"], entry["state"]) for entry in listed.json()["obligations"]] == [("acme$mine", "open")]


def test_the_pages_hold_each_obligation_once_in_order_and_each_judges_only_what_it_needs(
    real_ns_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """The order is the deadline, then the id. A page of one entry must not ask OpenFGA about every erasure there is."""
    client = real_ns_client
    _settings, grants = _governed(client, tmp_path)
    start = datetime.now(UTC) + timedelta(days=1)
    # Each deadline is given to two of them, so some page ends between two with the same deadline.
    uuids = [
        _obligation(f"acme$t{index}", tmp_path, deadline=start + timedelta(hours=index // 2), database_url=catalog_database.url, obligation_id=f"{index:032x}")
        for index in range(8)
    ]
    grants.grant("alice", *(("can_maintain", f"table:{table_uuid}") for table_uuid in uuids))
    act_as(client, "alice")
    judged: list[str] = []
    checks = grants.batch_check

    async def _counted(body: ClientBatchCheckRequest, options: dict[str, Any] | None = None) -> ClientBatchCheckResponse:
        judged.extend(item.object for item in body.checks)
        return await checks(body, options)

    monkeypatch.setattr(grants, "batch_check", _counted)

    first = client.get("/management/v1/erasures", params={"limit": 1}, headers=AUTH)
    judged_first = len(judged)
    listed, token = [row["table"] for row in first.json()["obligations"]], first.json()["page_token"]
    while token:
        page = client.get("/management/v1/erasures", params={"limit": 3, "page_token": token}, headers=AUTH).json()
        listed, token = [*listed, *(row["table"] for row in page["obligations"])], page["page_token"]

    assert first.status_code == 200, first.text
    assert listed == [f"acme$t{index}" for index in range(8)]
    assert judged_first <= 2, f"the first page of one row judged {judged_first} of {len(uuids)} records"
