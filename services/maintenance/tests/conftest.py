"""Shared fixtures for the maintenance suite: the catalog's own app, one dataset's pass, and recorders for the counters."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from lance_namespace import connect
from tests.postgres_server import PostgresDatabase

from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.storage.options import StorageOptions
from maintenance.core import metrics
from maintenance.core.config import MaintenanceSettings
from maintenance.services import credentials, table_pass
from maintenance.services.expiry import DatasetResult
from maintenance.services.naming import TableIds, policy_owners
from maintenance.services.plan import DatasetPlan, PlanContext
from tests import seeding


@pytest.fixture(autouse=True)
def _catalog_database(catalog_database: PostgresDatabase) -> PostgresDatabase:
    """Every catalog app this suite builds opens a database of the test's own (`tests.postgres_fixtures.catalog_database`)."""
    return catalog_database


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The catalog app over a real pylance `dir` namespace, with drops going to the trash.

    Rooted under `tmp_path / "catalog"`, so a test may keep datasets the catalog never registered beside it.
    """
    root = str(tmp_path / "catalog")
    monkeypatch.setenv("LANCE_REST_IMPL", "dir")
    monkeypatch.setenv("LANCE_REST_ROOT", root)
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")
    from catalog.api.dependencies import get_namespace, get_storage_options
    from catalog.core.config import get_settings
    from catalog.main import app

    get_settings.cache_clear()
    ns = connect("dir", {"root": root})
    app.dependency_overrides[get_namespace] = lambda: ns
    app.dependency_overrides[get_storage_options] = lambda: StorageOptions()
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def maintain_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database, catalog_database: PostgresDatabase
) -> Callable[..., DatasetResult]:
    """One dataset's pass through the table pass's real per-dataset path (`table_pass.maintain_dataset`), outside a task.

    ``plan`` stands in for what the policy registry resolves to, and ``table_id`` for the table the catalog's
    ``__manifest`` names the dataset as: maintenance acts on no dataset it cannot name that way ([[LH-520]]). The table
    carries a uuid as every catalog door gives one: its row in the catalog's database records it (the door's own, where a
    door made the table), and each namespace above it has its
    own in its ``__manifest`` row, since maintenance refuses a table whose policy owners it cannot identify ([[LH-523]]).
    A named dataset's due record lands under a control root in ``tmp_path``, where a pass would write it to the catalog's.
    """

    def _maintain(uri: str, settings: MaintenanceSettings, *, plan: DatasetPlan | None = None, table_id: str = "db$t") -> DatasetResult:
        if plan is not None:
            monkeypatch.setattr(table_pass, "resolve_plan", lambda *_a, **_k: plan.model_copy())
        now = datetime.now(UTC)
        settings = settings.model_copy(update={"control_root": str(tmp_path / "control")})
        segments = table_id.split(CATALOG_DELIMITER)
        if seeding.table_at(catalog_database.url, normalise(uri)) is None:
            seeding.put_table(catalog_database.url, str(uuid4()), name=table_id, location=normalise(uri))
        namespaces = {CATALOG_DELIMITER.join(segments[:depth]): str(uuid4()) for depth in range(1, len(segments))}
        ids = TableIds(by_location={normalise(uri): table_id}, namespace_uuids=namespaces)
        readings = table_pass.PassReadings(
            table_ids=ids,
            context=PlanContext(policies=[], now=now, older_than=timedelta(days=settings.older_than_days)),
            table=table_id,
            owners=policy_owners(ids, table_id, database=maintenance_database),
            database=maintenance_database,
        )
        return table_pass.maintain_dataset(uri, readings=readings, settings=settings)

    return _maintain


@pytest.fixture
def refused_added(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, dict[str, Any] | None]]:
    """Every `(amount, attributes)` the datasets-refused counter is asked to add."""
    seen: list[tuple[int, dict[str, Any] | None]] = []
    monkeypatch.setattr(metrics._refused, "add", lambda amount, attributes=None, **_: seen.append((amount, attributes)))
    return seen


@pytest.fixture
def parked_added(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, dict[str, Any] | None]]:
    """Every `(amount, attributes)` the `maintenance.tables.parked` counter is asked to add."""
    seen: list[tuple[int, dict[str, Any] | None]] = []
    monkeypatch.setattr(metrics._tables_parked, "add", lambda amount, attributes=None, **_: seen.append((amount, attributes)))
    return seen


@pytest.fixture
def catalog_calls_carry_no_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Maintenance's calls to the catalog carry no `Authorization` header, for a test whose catalog (a respx route or the
    app with authorization off) judges no caller; a test of the header itself requests `catalog_identity_token`."""
    monkeypatch.setattr(credentials, "service_headers", lambda _settings: {})


@pytest.fixture
def catalog_identity_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This pod's projected `rask-catalog` token as the kubelet leaves it: a file, named by the setting
    `MaintenanceSettings` reads, that every catalog call re-reads."""
    path = tmp_path / "rask-catalog-token"
    path.write_text("sa-token-one\n")
    monkeypatch.setenv("RASK_CATALOG_IDENTITY_TOKEN_FILE", str(path))
    return path
