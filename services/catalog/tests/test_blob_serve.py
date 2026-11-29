"""§9 P1 blob serving path — ``blob_serving.read_blob`` + the Range parsing.

Like ``test_blob_create.py``, the read tests run a REAL ``dir`` namespace + real pylance (no mocks):
they are the unit-level proof that a credential-less consumer gets exact payload bytes (full and
ranged, streamed in bounded windows) through the catalog, and that the probed pylance failure shapes
(a range past an empty payload, a bare ValueError on a dataset-less declared location) surface as a
precise 4xx instead of a 500.
"""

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

from catalog.api.v1.endpoints.data import _parse_range
from catalog.services import blob_serving
from catalog.services.blob_serving import BlobStream, read_blob
from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from lakehouse.database import Database
from lakehouse.records.location_claims import ClaimStore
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
        registry=None,
    )
    return namespace


def _door(ns, tmp_path: Path, table_id: list[str], database: Database) -> DoorTable:  # noqa: ANN001
    """``table_id`` as the blob door resolves it on ``ns``."""
    return door_table(ns, ClaimStore(control_root=str(tmp_path / "control")), table_id, announces=lambda _operation: True, database=database)


@pytest.fixture
def clips(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    return _door(ns, tmp_path, ["db", "clips"], catalog_pool)


# --- full + ranged reads ---------------------------------------------------- #


def test_read_blob_open_ended_and_suffix_ranges(clips: DoorTable) -> None:
    open_ended = read_blob(clips, StorageOptions(), column="payload", row=0, range_spec=(6, None))
    assert _bytes(open_ended) == b"world"
    assert (open_ended.start, open_ended.end) == (6, 10)

    suffix = read_blob(clips, StorageOptions(), column="payload", row=0, range_spec=(None, 5))
    assert _bytes(suffix) == b"world"
    assert (suffix.start, suffix.end) == (6, 10)

    # A suffix longer than the blob serves the whole payload (RFC 9110 §14.1.2).
    long_suffix = read_blob(clips, StorageOptions(), column="payload", row=0, range_spec=(None, 500))
    assert _bytes(long_suffix) == b"hello-world"
    assert (long_suffix.start, long_suffix.end) == (0, 10)


def test_read_blob_range_end_clamped_to_size(clips: DoorTable) -> None:
    # read_range itself REJECTS an over-length window (probed: ValueError "exceeds blob size"),
    # so the clamp here is what keeps `bytes=6-9999` a valid 206 instead of a 500.
    blob = read_blob(clips, StorageOptions(), column="payload", row=0, range_spec=(6, 9999))
    assert _bytes(blob) == b"world"
    assert (blob.start, blob.end, blob.size) == (6, 10, 11)


def test_read_blob_streams_in_bounded_windows(clips: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:
    # The chunk loop is what keeps a multi-GB payload out of catalog memory — pin its math by
    # shrinking the window: 11 bytes at window 4 must arrive as 4+4+3, byte-identical.
    monkeypatch.setattr(blob_serving, "_BLOB_CHUNK_BYTES", 4)
    blob = read_blob(clips, StorageOptions(), column="payload", row=0)
    pieces = list(blob.chunks())
    assert pieces == [b"hell", b"o-wo", b"rld"]


def test_read_blob_any_range_on_zero_length_is_unsatisfiable(clips: DoorTable) -> None:
    # RFC 9110: no byte of an empty payload is satisfiable — both plain and suffix ranges 416.
    for spec in ((0, 3), (None, 5)):
        blob = read_blob(clips, StorageOptions(), column="payload", row=3, range_spec=spec)
        assert blob.satisfiable is False
        assert blob.size == 0


# --- guards: each probed pylance failure shape → a precise 4xx -------------- #


def test_read_blob_declared_only_table_is_404_not_500(ns, tmp_path: Path, catalog_pool: Database) -> None:  # noqa: ANN001
    # A declared-but-never-written table has a location but NO dataset — lance raises a bare
    # ValueError("Dataset at path … was not found"), which must surface as TableNotFound, not 500.
    ns.declare_table(DeclareTableRequest(id=["db", "declared-only"]))
    with pytest.raises(TableNotFoundError, match="no readable dataset"):
        read_blob(_door(ns, tmp_path, ["db", "declared-only"], catalog_pool), StorageOptions(), column="payload", row=0)


def test_read_blob_rows_are_positional_after_delete(tmp_path: Path, catalog_pool: Database) -> None:
    # The documented contract: `row` is the POSITIONAL index at the served version. After a
    # delete, positions shift (probed: take_blobs indices stay consistent with count_rows).
    namespace = connect("dir", {"root": str(tmp_path)})
    namespace.create_namespace(CreateNamespaceRequest(id=["db"]))
    create_table(namespace, StorageOptions(), ["db", "d"], table=_blob_table([b"first", b"second"]), root=str(tmp_path), mode="create", registry=None)

    table = _door(namespace, tmp_path, ["db", "d"], catalog_pool)
    table.open(StorageOptions()).delete("id == 0")
    blob = read_blob(table, StorageOptions(), column="payload", row=0)
    assert _bytes(blob) == b"second"
    with pytest.raises(InvalidInputError, match="out of range"):
        read_blob(table, StorageOptions(), column="payload", row=1)


# --- the pure Range parser --------------------------------------------------- #


def test_a_range_empty_on_both_sides_is_ignored() -> None:
    assert _parse_range("bytes=-") is None


# --- authz tier pin ----------------------------------------------------------- #
