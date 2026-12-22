"""A malformed tag name answers the spec's 13.

Lance's own grammar refuses all but the over-long name, and the door only maps its `Ref is invalid` error, so a pylance that
words one differently fails here. The door bounds the length itself: a tag is one file named after it, and the store refuses
a key segment past 255 bytes with an error that carries no code.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, CreateTableTagRequest, connect

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.refs import create_tag
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


TABLE_ID = ["db", "rows"]
SCHEMA = pa.schema([pa.field("id", pa.int64())])


def _registry(tmp_path: Path) -> ControlRoot:
    """The control root the doors read, so the table holds its location under a uuid as every table does."""
    return ControlRoot(control_root=str(tmp_path / "control"), storage_options={})


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    root = str(tmp_path / "data")
    namespace = connect("dir", {"root": root})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1], pa.int64())}, schema=SCHEMA),
        root=root,
        mode="create",
        claims=judged(_registry(tmp_path), catalog_pool),
        holder="db$rows",
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def _create(table: DoorTable, tag: str) -> int | None:
    """Create the tag and return the spec code it answered, or None if it succeeded."""
    try:
        create_tag(table, StorageOptions(), CreateTableTagRequest(id=TABLE_ID, tag=tag, version=1))
    except Exception as exc:  # noqa: BLE001 — the CODE is the subject
        return getattr(exc, "code", None)
    return None


@pytest.mark.parametrize(
    ("shape", "tag"),
    [
        ("empty", ""),
        ("a separator, which a branch allows and a tag does not", "feature/x"),
        pytest.param("a 256-byte ref file, past one key segment", "a" * 251, id="ref-file-past-a-key-segment"),
    ],
)
def test_a_malformed_tag_name_answers_invalid_input(table: DoorTable, shape: str, tag: str) -> None:  # noqa: ANN001
    assert _create(table, tag) == 13, f"{shape}: answered something other than InvalidInput"


@pytest.mark.parametrize("tag", ["main"])
def test_a_legal_tag_name_is_accepted(table: DoorTable, tag: str) -> None:  # noqa: ANN001
    """`main` is reserved for branches only, so the branch name guard must not be applied to tags."""
    assert _create(table, tag) is None
