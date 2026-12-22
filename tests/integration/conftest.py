"""The integration suite's catalog clients: on a mock namespace (`client`), on a real one with authorization off
(`real_ns_client`), and on a real one with it on (`governed_catalog`)."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance_namespace import DescribeNamespaceResponse, DescribeTableResponse, LanceNamespace
from pydantic import SecretStr

from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.governed_catalog import GovernedCatalog, governed_catalog_app
from tests.postgres_server import PostgresDatabase


@pytest.fixture(autouse=True)
def _catalog_database(catalog_database: PostgresDatabase) -> PostgresDatabase:
    """Give every catalog app this suite builds a database of the test's own."""
    return catalog_database


@pytest.fixture
def fake_ns() -> MagicMock:
    return MagicMock(spec=LanceNamespace)


@pytest.fixture
def real_ns_client(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A client of the catalog on a real `dir` namespace under `tmp_path`, with authorization off."""
    from lance_namespace import connect

    monkeypatch.setenv("LANCE_REST_IMPL", "dir")
    monkeypatch.setenv("LANCE_REST_ROOT", str(tmp_path))
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "test")

    from catalog.core.config import get_settings

    get_settings.cache_clear()
    ns = connect("dir", {"root": str(tmp_path)})

    from catalog.api.dependencies import get_namespace, get_storage_options
    from catalog.main import app

    app.dependency_overrides[get_namespace] = lambda: ns
    app.dependency_overrides[get_storage_options] = lambda: StorageOptions()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def client(fake_ns: MagicMock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[TestClient]:
    """A client of the catalog on `fake_ns`, for routing, request assembly and error mapping.

    The mock answers what the test told it, so a claim about what Lance does or writes needs `real_ns_client`.
    """
    monkeypatch.setenv("LANCE_REST_IMPL", "dir")
    monkeypatch.setenv("LANCE_REST_ROOT", str(tmp_path))
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "test")

    from catalog.core.config import get_settings

    get_settings.cache_clear()

    from catalog.api.dependencies import get_namespace, get_storage_options
    from catalog.main import app

    app.dependency_overrides[get_namespace] = lambda: fake_ns
    # A test may describe a location on S3, and no S3 client is built from options without a key pair.
    app.dependency_overrides[get_storage_options] = lambda: StorageOptions(key_pair=S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")))
    # A data door opens the dataset the namespace describes before it calls the backend, so the mock describes a real one
    # for every id; a location that holds no table would answer 404.
    described = tmp_path / "described.lance"
    lance.write_dataset(pa.table({"id": pa.array([0], pa.int64())}), str(described), data_storage_version="2.2", enable_stable_row_ids=True)
    fake_ns.describe_table.return_value = DescribeTableResponse(location=str(described), table_uri=str(described))
    # Every write reads its namespace's properties, and a namespace a door made carries its uuid there.
    fake_ns.describe_namespace.return_value = DescribeNamespaceResponse(properties={UUID_PROPERTY: str(uuid4())})
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.fixture
def claim_described(client: TestClient, fake_ns: MagicMock, catalog_database: PostgresDatabase) -> Callable[[str], str]:
    """A callable that writes the row a table's create leaves, at the location `fake_ns` describes, and returns its uuid.

    A door that acts on a table, or keeps a record for it, needs that row.
    """

    def _claim(table: str) -> str:
        minted = str(uuid4())
        seeding.put_table(catalog_database.url, minted, name=table, location=fake_ns.describe_table.return_value.location)
        return minted

    return _claim


@pytest.fixture
def governed_catalog(  # noqa: PLR0913 — the root conftest's fixtures
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> Iterator[GovernedCatalog]:
    """The catalog on a real `dir` namespace, taking signed-in callers only and deciding on an OpenFGA store of this test's own.

    `GovernedCatalog.serve_warehouse` adds a tenant warehouse, on a moto server.
    """
    with governed_catalog_app(openfga_store, dex_issuer, tmp_path, monkeypatch, database_url=catalog_database.url, LANCE_S3_ENDPOINT=moto_url) as catalog:
        yield catalog
