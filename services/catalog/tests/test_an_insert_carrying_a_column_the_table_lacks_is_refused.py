"""An insert carrying a column the table does not have is refused, naming the column.

The door selects the table's columns by name, so an extra one would be dropped while the caller believes it was stored.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, InvalidInputError, connect

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import coerce_insert_arrow
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import BODY_LIMIT, door_table


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("s", pa.string())])


@pytest.fixture
def ns(tmp_path: Path):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1], pa.int64()), "s": pa.array(["a"])}, schema=SCHEMA),
        root=str(tmp_path / "data"),
        mode="create",
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_a_column_the_table_lacks_is_refused_by_name(table: DoorTable) -> None:
    payload = pa.table({"id": pa.array([2], pa.int64()), "s": pa.array(["b"]), "OOPS": pa.array(["gone"])})

    with pytest.raises(InvalidInputError, match="column\\(s\\) the table does not have: OOPS"):
        coerce_insert_arrow(table, StorageOptions(), encode_arrow_stream(payload), max_bytes=BODY_LIMIT)
