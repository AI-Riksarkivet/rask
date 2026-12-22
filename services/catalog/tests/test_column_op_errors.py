"""`column_op` answers a caller's mistake as one, and leaves a store's failure alone."""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import (
    AlterTableDropColumnsRequest,
    CreateNamespaceRequest,
    LanceNamespaceError,
    connect,
)

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.schema import drop_columns
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table


#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "update"}


@pytest.fixture
def table(tmp_path: Path, catalog_pool: Database) -> DoorTable:
    ns = connect("dir", {"root": str(tmp_path)})
    ns.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(ns, StorageOptions(), ["db", "t"], table=pa.table({"id": [1, 2, 3], "v": ["a", "b", "c"]}), root=str(tmp_path), mode="create")
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), ["db", "t"], database=catalog_pool)


def test_a_storage_failure_on_a_column_op_is_not_blamed_on_the_caller(table: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lance raises `drop_columns`' user errors as bare `ValueError` or `OSError`, so the translator matches on the message.

    Matching on the class would answer "fix your columns" while the store is down. The failure is staged inside Lance's
    own operation, the only part the translator wraps.
    """

    def boom(_dataset: lance.LanceDataset, columns: list[str]) -> None:
        raise OSError("object store unreachable")

    monkeypatch.setattr(lance.LanceDataset, "drop_columns", boom)
    with pytest.raises(OSError, match="unreachable") as caught:
        drop_columns(table, StorageOptions(), AlterTableDropColumnsRequest(id=["db", "t"], columns=["v"]), transaction_properties=STAMP)
    assert not isinstance(caught.value, LanceNamespaceError), "a storage outage was minted into a domain error"
