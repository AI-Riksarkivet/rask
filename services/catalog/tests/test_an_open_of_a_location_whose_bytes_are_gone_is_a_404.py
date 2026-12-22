"""A registered table whose bytes are gone answers 404.

pylance raises a `ValueError` for it, which would otherwise reach the client as a fault of the catalog.
"""

from pathlib import Path
from urllib.parse import urlparse

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, TableNotFoundError, connect
from tables_by_name import open_by_name

from catalog.core.namespace import open_resolved_dataset
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.storage.options import StorageOptions
from tests.door_tables import record_judge


TABLE_ID = ["db", "pages"]


def _table() -> pa.Table:
    return pa.table({"id": pa.array([1, 2, 3], pa.int64())})


@pytest.fixture
def ns(tmp_path: Path):  # noqa: ANN201 — LanceNamespace, runtime-only
    namespace = connect("dir", {"root": str(tmp_path)})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(namespace, StorageOptions(), TABLE_ID, table=_table(), root=str(tmp_path), mode="create")
    return namespace


def test_a_registration_whose_bytes_are_gone_is_a_404(ns, catalog_pool: Database) -> None:  # noqa: ANN001
    uri = open_by_name(ns, StorageOptions(), TABLE_ID).uri
    versions = Path(urlparse(uri).path) / "_versions"
    for f in versions.iterdir():
        f.unlink()
    versions.rmdir()

    with pytest.raises(TableNotFoundError, match=Path(urlparse(uri).path).name):
        open_resolved_dataset(uri, StorageOptions(), TABLE_ID, judge=record_judge(catalog_pool))
