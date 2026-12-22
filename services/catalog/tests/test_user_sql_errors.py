"""A mistake in the SQL a caller sends to update or delete is refused as invalid input, with Lance's own message.

Lance raises a `ValueError` from `update()` and an `OSError` from `delete()` for the same mistake, so the catalog tells it
by the text "Invalid user input" and not by the class.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import (
    CreateNamespaceRequest,
    DeleteFromTableRequest,
    InvalidInputError,
    UpdateTableRequest,
    connect,
)

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import delete_from_table, update_table
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table


#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "update"}


@pytest.fixture
def table(tmp_path: Path, catalog_pool: Database) -> DoorTable:
    """A two-column table (`id`, `v`) in a real dir namespace."""
    ns = connect("dir", {"root": str(tmp_path)})
    ns.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(ns, StorageOptions(), ["db", "t"], table=pa.table({"id": [1, 2, 3], "v": ["a", "b", "c"]}), root=str(tmp_path), mode="create")
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), ["db", "t"], database=catalog_pool)


def test_update_with_an_unknown_column_is_invalid_input(table: DoorTable) -> None:
    # Without quotes `Z` is a column, and the table has none of that name.
    with pytest.raises(InvalidInputError) as caught:
        update_table(table, StorageOptions(), UpdateTableRequest(id=["db", "t"], updates=[["v", "Z"]], predicate="id = 3"), transaction_properties=STAMP)
    message = str(caught.value)
    assert "invalid update expression" in message
    # Lance's text names the columns that exist.
    assert "No field named" in message
    assert "id, v" in message
    assert "Invalid user input" not in message
    # Lance ends its message with the Rust source line that raised it, which is cut off.
    assert ".rs:" not in message


def test_delete_with_a_bad_predicate_is_invalid_input(table: DoorTable) -> None:
    with pytest.raises(InvalidInputError):
        delete_from_table(table, StorageOptions(), DeleteFromTableRequest(id=["db", "t"], predicate="nosuchcol = 3"), transaction_properties=STAMP)


def test_a_storage_failure_is_not_reclassified(table: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    """An `OSError` without Lance's marker is an outage, and must not tell the caller to correct the query."""

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("object store unreachable")

    monkeypatch.setattr("catalog.services.table_claims.open_resolved_dataset", boom)
    with pytest.raises(OSError, match="unreachable"):
        update_table(table, StorageOptions(), UpdateTableRequest(id=["db", "t"], updates=[["v", "'Z'"]], predicate="id = 3"), transaction_properties=STAMP)
