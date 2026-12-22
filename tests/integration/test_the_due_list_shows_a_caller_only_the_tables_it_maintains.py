"""The list of tables due for maintenance shows a caller only the tables they may maintain.

Maintenance writes the records, and the catalog answers the list.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.dependencies import request_settings
from catalog.core.config import Settings, get_settings
from lakehouse.database import SCHEMA
from lakehouse.records import maintenance_due
from lakehouse.records.maintenance_due import CompactionDue, DueRecord
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import governed_settings
from tests.governed_catalog import GovernedCatalog
from tests.integration.openfga_grants import Grants, act_as
from tests.postgres_server import PostgresDatabase


AUTH = {"Authorization": "Bearer t"}
DUE = CompactionDue(fragments=5, candidate_fragments=5, tasks=1)


def _governed(client: TestClient, tmp_path: Path) -> tuple[Settings, Grants]:
    """Turn sign-in and authorization on, with an in-memory stand-in for OpenFGA that allows the grants it is given."""
    settings = governed_settings(root=str(tmp_path))
    app_of(client).dependency_overrides[request_settings] = lambda: settings
    app_of(client).state.oidc = MagicMock()
    grants = Grants()
    app_of(client).state.fga = grants
    return settings, grants


def _recorded(settings: Settings, table: str, tmp_path: Path, database_url: str) -> DueRecord:
    """Write the row of `table` and a due record for it."""
    table_uuid, location = str(uuid4()), f"{tmp_path}/{uuid4()}"
    seeding.put_table(database_url, table_uuid, name=table, location=location)
    record = DueRecord(table=table, uuid=table_uuid, location=location, version=6, compaction=DUE, evaluated_at=datetime.now(UTC))
    seeding.put_due(database_url, record)
    return record


def test_a_caller_sees_only_the_due_tables_it_maintains(governed_catalog: GovernedCatalog, tmp_path: Path, catalog_database: PostgresDatabase) -> None:
    settings = get_settings()
    mine, _theirs, gone = (_recorded(settings, table, tmp_path, catalog_database.url) for table in ("acme$mine", "acme$theirs", "acme$gone"))
    # A dropped table is shown to nobody. Alice still holds a grant on it, as she would until its files are deleted.
    seeding.put_trash(catalog_database.url, gone.uuid, name=gone.table, location=gone.location)
    seeding.put_due(catalog_database.url, gone.model_copy(update={"table": "acme$mine"}))
    governed_catalog.store.write(*((governed_catalog.person("alice"), "maintainer", f"table:{record.uuid}") for record in (mine, gone)))
    # A record that cannot be read is left out, and the rest of the list is still answered.
    unread = _recorded(settings, "acme$unread", tmp_path, catalog_database.url)
    with psycopg.connect(catalog_database.url, autocommit=True) as connection:
        connection.execute(f"UPDATE {SCHEMA}.maintenance_due SET due = %s WHERE object_uuid = %s", (Jsonb({"not": "a record"}), unread.uuid))  # noqa: S608 — the schema is a constant
    governed_catalog.store.write((governed_catalog.person("alice"), "maintainer", f"table:{unread.uuid}"))

    listed = governed_catalog.client.get("/management/v1/maintenance/due", headers=governed_catalog.bearer("alice"))

    assert listed.status_code == 200, listed.text
    assert [(table["table"], table["uuid"]) for table in listed.json()["tables"]] == [("acme$mine", mine.uuid)]


def test_a_walk_a_page_at_a_time_reads_each_record_a_bounded_number_of_times(
    real_ns_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase
) -> None:
    """A page reads only the records it needs. Reading the whole list for every page would grow with its square."""
    client = real_ns_client
    settings, grants = _governed(client, tmp_path)
    records = [_recorded(settings, f"acme$t{index}", tmp_path, catalog_database.url) for index in range(4)]
    grants.grant("alice", *(("can_maintain", f"table:{record.uuid}") for record in records[1:]))
    act_as(client, "alice")
    read: list[str] = []
    reads = maintenance_due.read_due

    async def _reads(session: AsyncSession, table_uuids: Sequence[str]) -> dict[str, DueRecord]:
        read.extend(table_uuids)
        return await reads(session, table_uuids)

    monkeypatch.setattr(maintenance_due, "read_due", _reads)

    walked: list[str] = []
    token: str | None = None
    for _ in range(len(records) + 1):
        page = client.get("/management/v1/maintenance/due", params={"limit": 1, **({"page_token": token} if token else {})}, headers=AUTH)
        assert page.status_code == 200, page.text
        walked.extend(table["table"] for table in page.json()["tables"])
        if (token := page.json()["page_token"]) is None:
            break

    assert sorted(walked) == ["acme$t1", "acme$t2", "acme$t3"]
    assert len(read) < 2 * len(records), f"the walk read {len(read)} records for {len(records)} held"
