"""Maintenance leaves a table in the trash alone, so that an undrop gives back the version history the table had.

The dropped table's files stay where they were, and a cleanup of them could not be undone.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import lance
import pyarrow as pa
import pytest
from tests.postgres_server import PostgresDatabase

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.records import maintenance_due
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.expiry import ExpiryPolicy
from maintenance.services.naming import TableIds
from maintenance.services.table_pass import TableTask, run_table_pass
from tests import seeding


def _dataset(path: Path) -> str:
    """A dataset of two versions, so that a pass would have one to reclaim."""
    uri = str(path)
    table = pa.table({"n": pa.array([1, 2], pa.int64())})
    lance.write_dataset(table, uri, mode="overwrite")
    lance.write_dataset(table, uri, mode="append")
    return uri


@pytest.fixture
def settings(tmp_path: Path) -> MaintenanceSettings:
    control = tmp_path / "control"
    control.mkdir()
    return MaintenanceSettings(MAINTENANCE_CONTROL_ROOT=str(control))


def _governed(uri: str, table: str, database_url: str, monkeypatch: pytest.MonkeyPatch) -> TableTask:
    """Records the dataset at `uri` as the catalog's table `table`, and returns that table's task."""
    uuid = str(uuid4())
    seeding.put_table(database_url, uuid, name=table, location=normalise(uri))
    named = TableIds(by_location={normalise(uri): table}, namespace_uuids={"db": str(uuid4())})
    monkeypatch.setattr(table_pass, "table_ids_of", lambda *_a, **_k: named)
    return TableTask(uuid=uuid, location=uri)


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every dataset, a branch included, whose reclaimable versions a pass counted. It does so before it deletes any."""
    seen: list[str] = []
    real = table_pass.count_reclaimable

    def _spy(ds: lance.LanceDataset, policy: ExpiryPolicy, versions: Sequence[Mapping[str, Any]], *, now: datetime, at: datetime | None = None) -> int:
        seen.append(ds.uri)
        return real(ds, policy, versions, now=now, at=at)

    monkeypatch.setattr(table_pass, "count_reclaimable", _spy)
    return seen


@pytest.mark.parametrize("past_its_deadline", [pytest.param(False, id="inside-its-window"), pytest.param(True, id="past-its-deadline-and-unpurged")])
def test_a_trashed_tables_task_touches_nothing(
    tmp_path: Path,
    settings: MaintenanceSettings,
    monkeypatch: pytest.MonkeyPatch,
    reached: list[str],
    past_its_deadline: bool,
    maintenance_database: Database,
    catalog_database: PostgresDatabase,
) -> None:
    """Past its deadline the table may be purged, and until it is an undrop still brings it back."""
    dropped = _dataset(tmp_path / "dropped.lance")
    lance.dataset(dropped).create_branch("backfill")
    trashed = _governed(dropped, "db$dropped", catalog_database.url, monkeypatch)
    dropped_at = datetime.now(UTC) - (timedelta(days=30) if past_its_deadline else timedelta(0))
    seeding.put_trash(catalog_database.url, trashed.uuid, name="db$dropped", location=dropped, dropped_at=dropped_at, deadline=dropped_at + timedelta(days=7))
    versions = [version["version"] for version in lance.dataset(dropped).versions()]

    frozen = run_table_pass(trashed, settings, database=maintenance_database)

    assert (frozen.ended, frozen.next_due, reached) == ("trashed", None, []), "a pass reached a table the grace window promises is frozen"
    assert [version["version"] for version in lance.dataset(dropped).versions()] == versions


def test_a_task_naming_a_table_at_anothers_location_leaves_that_tables_due_record(
    tmp_path: Path, settings: MaintenanceSettings, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    """The location in a task may be wrong. Another table there does not show that the named table is gone, so its due
    record stays."""
    standing = _governed(_dataset(tmp_path / "standing.lance"), "db$standing", catalog_database.url, monkeypatch)
    elsewhere = _governed(_dataset(tmp_path / "elsewhere.lance"), "db$elsewhere", catalog_database.url, monkeypatch)
    due = maintenance_due.DueRecord(table="db$standing", uuid=standing.uuid, location=standing.location, version=2, evaluated_at=datetime.now(UTC))
    seeding.put_due(catalog_database.url, due)

    misaddressed = run_table_pass(TableTask(uuid=standing.uuid, location=elsewhere.location), settings, database=maintenance_database)

    assert (misaddressed.ended, seeding.read_due(catalog_database.url, standing.uuid)) == ("gone", due)
