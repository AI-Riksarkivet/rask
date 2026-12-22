"""The schema-metadata write answers the table's map without the internal `lineage.*` keys.

Lance's `update_schema_metadata` answers the whole map. A caller shown the internal keys would take them for properties
of its own and save them back.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, connect

from catalog.services.table_claims import DoorTable
from catalog.services.tables import creation, schema
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


TABLE_ID = ["db", "rows"]
#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "update_schema_metadata"}
SCHEMA = pa.schema([pa.field("id", pa.int64())])
INTERNAL = "lineage.run_id"


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    creation.create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1], pa.int64())}, schema=SCHEMA),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    schema.update_schema_metadata(
        door_table(namespace, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool),
        StorageOptions(),
        {INTERNAL: "r-123"},
        transaction_properties=STAMP,
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_the_write_answers_the_map_without_the_internal_key(table: DoorTable) -> None:
    answer, _ = schema.update_schema_metadata(table, StorageOptions(), {"owner": "bob"}, transaction_properties=STAMP)

    assert answer == {"owner": "bob"}, f"the write answered the internal key, or lost the caller's: {answer}"
