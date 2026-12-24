"""A mutating table operation opens its dataset once, and answers the version its commit made.

Each open costs a describe at the namespace and reads at the object store.
"""

from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from lance_namespace import (
    AlterTableAddColumnsRequest,
    AlterTableDropColumnsRequest,
    CreateNamespaceRequest,
    DeleteFromTableRequest,
    UpdateTableRequest,
    connect,
)

from catalog.core.expression_bounds import refuse_unbounded_expressions
from catalog.services import table_claims
from catalog.services.table_claims import DoorTable
from catalog.services.tables import creation, schema, writes
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


@pytest.fixture
def table(tmp_path: Path, catalog_pool: Database) -> DoorTable:
    """`db$t` as a door acts on it."""
    backend = connect("dir", {"root": str(tmp_path)})
    backend.create_namespace(CreateNamespaceRequest(id=["db"]))
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    rows = pa.table({"id": [1, 2, 3], "v": ["a", "b", "c"]})
    creation.create_table(
        backend,
        StorageOptions(),
        ["db", "t"],
        table=rows,
        root=str(tmp_path),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder="db$t",
    )
    return door_table(backend, ControlRoot(control_root=str(tmp_path / "control")), ["db", "t"], database=catalog_pool)


@pytest.fixture
def opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every open of the door's table, which still happens."""
    seen: list[str] = []
    real = table_claims.open_resolved_dataset

    def counting(*args: Any, **kwargs: Any) -> Any:
        seen.append("open")
        return real(*args, **kwargs)

    monkeypatch.setattr(table_claims, "open_resolved_dataset", counting)
    return seen


#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "update"}


def _ops(table: DoorTable) -> dict[str, Any]:
    return {
        "delete_from_table": lambda: writes.delete_from_table(
            table, StorageOptions(), DeleteFromTableRequest(id=["db", "t"], predicate="id = 1"), transaction_properties=STAMP
        ),
        "update_table": lambda: writes.update_table(
            table, StorageOptions(), UpdateTableRequest(id=["db", "t"], updates=[["v", "'z'"]]), transaction_properties=STAMP
        ),
        "add_columns": lambda: schema.add_columns(
            table,
            StorageOptions(),
            AlterTableAddColumnsRequest(id=["db", "t"], new_columns=[{"name": "doubled", "expression": "id * 2"}]),
            built=refuse_unbounded_expressions([("new_columns", "id * 2")]),
            transaction_properties=STAMP,
        ),
        "drop_columns": lambda: schema.drop_columns(
            table, StorageOptions(), AlterTableDropColumnsRequest(id=["db", "t"], columns=["v"]), transaction_properties=STAMP
        ),
        "update_field_metadata": lambda: schema.update_field_metadata(
            table, StorageOptions(), [{"path": "id", "metadata": {"unit": "px"}}], transaction_properties=STAMP
        ),
    }


@pytest.mark.parametrize("op", ["delete_from_table", "update_table", "add_columns", "drop_columns", "update_field_metadata"])
def test_a_mutating_op_opens_the_dataset_exactly_once(op: str, table: DoorTable, opens: list[str]) -> None:
    response = _ops(table)[op]()
    assert opens, f"{op} never opened a dataset — the tally is not seeing the op"
    assert len(opens) == 1, f"{op} opened the dataset {len(opens)}x; the version readback is a second full describe + open"
    assert int(response.version) == 2, f"{op} reported version {response.version!r}, not the version it just committed"
