"""A merge that fails answers its spec code on main and on a branch: a schema mismatch is 20, a key column the table
lacks is 13."""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, MergeInsertIntoTableRequest, TableNotFoundError, connect
from tables_by_name import open_by_name

from catalog.core.namespace import open_resolved_dataset_unchecked
from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import merge_insert_into_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import BODY_LIMIT, door_table


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("s", pa.string())])
BRANCH = "work"


def _base() -> pa.Table:
    return pa.table({"id": pa.array([1, 2, 3], pa.int64()), "s": pa.array(["a", "b", "c"])}, schema=SCHEMA)


@pytest.fixture
def ns(tmp_path: Path):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(namespace, StorageOptions(), TABLE_ID, table=_base(), root=str(tmp_path / "data"), mode="create")
    open_by_name(namespace, StorageOptions(), TABLE_ID).create_branch(BRANCH, None)
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as the merge door acts on it."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def _code(table: DoorTable, *, branch: str | None, on: str, payload: pa.Table) -> int | None:
    """The spec code a merge answered, or None if it did not fail."""
    request = MergeInsertIntoTableRequest(id=TABLE_ID, on=[on], when_matched_update_all=True, branch=branch)
    try:
        merge_insert_into_table(table, StorageOptions(), request, data=encode_arrow_stream(payload), max_bytes=BODY_LIMIT, transaction_properties={})
    except Exception as exc:  # noqa: BLE001 — any class may carry the code
        return getattr(exc, "code", None)
    return None


@pytest.mark.parametrize("branch", [pytest.param(None, id="main"), pytest.param(BRANCH, id="a-branch")])
@pytest.mark.parametrize(
    ("on", "payload", "code"),
    [
        pytest.param("id", pa.table({"id": pa.array([1], pa.int64()), "s": pa.array([9], pa.int64())}), 20, id="a-wrong-arrow-type"),
        pytest.param("nosuchcol", _base(), 13, id="a-key-column-that-does-not-exist"),
    ],
)
def test_a_failed_merge_insert_answers_its_spec_code_on_every_ref(table: DoorTable, branch: str | None, on: str, payload: pa.Table, code: int) -> None:
    assert _code(table, branch=branch, on=on, payload=payload) == code


@pytest.mark.parametrize("branch", [pytest.param(None, id="main"), pytest.param(BRANCH, id="a-branch")])
def test_a_table_whose_dataset_is_gone_is_not_found_on_either_ref(tmp_path: Path, branch: str | None) -> None:
    """A registration whose bytes are gone answers table not found (4)."""
    with pytest.raises(TableNotFoundError):
        open_resolved_dataset_unchecked(str(tmp_path / "gone.lance"), StorageOptions(), TABLE_ID, branch=branch)
