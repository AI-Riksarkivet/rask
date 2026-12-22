"""What the blob door reads that no response shows: `blob_serving.read_blob` on real pylance."""

from pathlib import Path

import pyarrow as pa
import pytest
from lance import blob_array, blob_field
from lance_namespace import (
    CreateNamespaceRequest,
    DeclareTableRequest,
    InvalidInputError,
    TableNotFoundError,
    connect,
)

from catalog.services import blob_serving
from catalog.services.blob_serving import BlobStream, read_blob
from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table


def _blob_schema() -> pa.Schema:
    return pa.schema([pa.field("id", pa.int64()), blob_field("payload"), pa.field("src", pa.string())])


def _blob_table(payloads: list[bytes | None]) -> pa.Table:
    return pa.table(
        {
            "id": list(range(len(payloads))),
            "payload": blob_array(payloads),
            "src": ["cam"] * len(payloads),
        },
        schema=_blob_schema(),
    )


def _bytes(blob: BlobStream) -> bytes:
    return b"".join(blob.chunks())


@pytest.fixture
def ns(tmp_path: Path):
    namespace = connect("dir", {"root": str(tmp_path)})
    namespace.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(
        namespace,
        StorageOptions(),
        ["db", "clips"],
        table=_blob_table([b"hello-world", b"X" * 100, None, b""]),
        root=str(tmp_path),
        mode="create",
    )
    return namespace


def _door(ns, tmp_path: Path, table_id: list[str], database: Database) -> DoorTable:  # noqa: ANN001
    """`table_id` as the blob door resolves it on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), table_id, database=database)


@pytest.fixture
def clips(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    return _door(ns, tmp_path, ["db", "clips"], catalog_pool)


def test_read_blob_streams_in_bounded_windows(clips: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    # The window keeps a payload of many GB out of the catalog's memory. Here 11 bytes meet a window of 4.
    monkeypatch.setattr(blob_serving, "_BLOB_CHUNK_BYTES", 4)
    blob = read_blob(clips, StorageOptions(), column="payload", row=0)
    pieces = list(blob.chunks())
    assert pieces == [b"hell", b"o-wo", b"rld"]


def test_read_blob_declared_only_table_is_404_not_500(ns, tmp_path: Path, catalog_pool: Database) -> None:  # noqa: ANN001
    # A declared table has a location and no dataset, for which Lance raises a bare ValueError.
    ns.declare_table(DeclareTableRequest(id=["db", "declared-only"]))
    with pytest.raises(TableNotFoundError, match="no readable dataset"):
        read_blob(_door(ns, tmp_path, ["db", "declared-only"], catalog_pool), StorageOptions(), column="payload", row=0)


def test_read_blob_rows_are_positional_after_delete(tmp_path: Path, catalog_pool: Database) -> None:
    # `row` is a position at the served version, so a delete shifts the rows after it.
    namespace = connect("dir", {"root": str(tmp_path)})
    namespace.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(namespace, StorageOptions(), ["db", "d"], table=_blob_table([b"first", b"second"]), root=str(tmp_path), mode="create")

    table = _door(namespace, tmp_path, ["db", "d"], catalog_pool)
    table.open(StorageOptions()).delete("id == 0")
    blob = read_blob(table, StorageOptions(), column="payload", row=0)
    assert _bytes(blob) == b"second"
    with pytest.raises(InvalidInputError, match="out of range"):
        read_blob(table, StorageOptions(), column="payload", row=1)
