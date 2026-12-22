"""An insert's rows are aligned to the schema of the branch the request names.

The alignment drops columns the schema does not hold, so aligning to main's would lose a column only the branch has, and
the insert would still succeed.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, InsertIntoTableRequest, connect
from tables_by_name import open_by_name

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import coerce_insert_arrow, insert_into_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import BODY_LIMIT, door_table, judged


TABLE_ID = ["db", "rows"]
MAIN_SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("s", pa.string())])
BRANCH = "work"

#: The column only the branch has.
BRANCH_ONLY = "note"


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    """A table and a branch of it with one column more, without which the two alignments could not be told apart."""
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1], pa.int64()), "s": pa.array(["a"])}, schema=MAIN_SCHEMA),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    dataset = open_by_name(namespace, StorageOptions(), TABLE_ID)
    dataset.create_branch(BRANCH, None)
    branch_dataset = open_by_name(namespace, StorageOptions(), TABLE_ID, branch=BRANCH)
    branch_dataset.add_columns({BRANCH_ONLY: "cast(null as string)"})
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_a_branch_insert_lands_the_branch_only_column(ns, table: DoorTable) -> None:  # noqa: ANN001
    payload = pa.table({"id": pa.array([2], pa.int64()), "s": pa.array(["b"]), BRANCH_ONLY: pa.array(["keep me"])})
    data = coerce_insert_arrow(table, StorageOptions(), encode_arrow_stream(payload), branch=BRANCH, max_bytes=BODY_LIMIT)

    insert_into_table(
        table, StorageOptions(), InsertIntoTableRequest(id=TABLE_ID, mode="append", branch=BRANCH), data=data, max_bytes=BODY_LIMIT, transaction_properties={}
    )

    written = open_by_name(ns, StorageOptions(), TABLE_ID, branch=BRANCH).to_table().to_pydict()
    assert "keep me" in (written.get(BRANCH_ONLY) or []), f"the branch row lost its {BRANCH_ONLY!r} value: {written}"
