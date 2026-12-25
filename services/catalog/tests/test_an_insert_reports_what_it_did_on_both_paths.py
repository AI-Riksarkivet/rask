"""An insert reports the version it made and the rows it wrote, on main and on a branch alike.

The native backend answers an insert with an empty response, so the door has to fill both fields.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, InsertIntoTableRequest, connect
from tables_by_name import open_by_name

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import insert_into_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import BODY_LIMIT, door_table, judged


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("s", pa.string())])
BRANCH = "work"


def _rows(start: int) -> pa.Table:
    return pa.table({"id": pa.array([start, start + 1], pa.int64()), "s": pa.array(["x", "y"])}, schema=SCHEMA)


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=_rows(1),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(registry, catalog_pool),
        holder="$".join(TABLE_ID),
    )
    open_by_name(namespace, StorageOptions(), TABLE_ID).create_branch(BRANCH, None)
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_both_paths_report_the_same_shape_for_the_same_payload(table: DoorTable) -> None:
    main, _ = insert_into_table(
        table,
        StorageOptions(),
        InsertIntoTableRequest(id=TABLE_ID, mode="append"),
        data=encode_arrow_stream(_rows(20)),
        max_bytes=BODY_LIMIT,
        transaction_properties={},
    )
    branched, _ = insert_into_table(
        table,
        StorageOptions(),
        InsertIntoTableRequest(id=TABLE_ID, mode="append", branch=BRANCH),
        data=encode_arrow_stream(_rows(30)),
        max_bytes=BODY_LIMIT,
        transaction_properties={},
    )

    assert main.num_inserted_rows == 2, f"the MAIN path did not report the rows it wrote: {main}"
    assert branched.num_inserted_rows == 2, f"the BRANCH path did not report the rows it wrote: {branched}"
    assert main.version is not None, "the main path reported no version for a write that minted one"
    assert branched.version is not None
