"""An append Lance gives up on because the table is busy is a retryable conflict, not a server fault.

Lance raises a plain `OSError` after 30 s of losing to other writers. Nothing was committed, so sending the append again is
safe. The error is raised by a stand-in, since which writer loses a race cannot be staged on demand.
"""

from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import ConcurrentModificationError, CreateNamespaceRequest, InsertIntoTableRequest, connect
from tables_by_name import open_by_name

from catalog.services import commit_attempts
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import insert_into_table
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged
from tests.exported_points import Exported


TABLE_ID = ["wh", "busy"]
#: Lance's own message, copied from a catalog's log.
_GAVE_UP = "Too many concurrent writers. Attempted 6 times, but failed on retry_timeout of 30.000 seconds., /home/runner/work/lance/lance/rust/lance/src/io/commit.rs:128:5"


def test_an_append_lance_gives_up_on_is_answered_as_a_conflict_to_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_pool: Database) -> None:
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1], pa.int64())}),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    table = door_table(namespace, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)

    def gives_up(*_args: object, **_kwargs: object) -> None:
        raise OSError(_GAVE_UP)

    monkeypatch.setattr(lance.LanceDataset, "insert", gives_up)
    exported = Exported()
    monkeypatch.setattr(commit_attempts, "_attempts", exported.meter.create_counter("catalog.commit.attempts"))

    with pytest.raises(ConcurrentModificationError, match="send the write again"):
        insert_into_table(
            table,
            StorageOptions(),
            InsertIntoTableRequest(id=TABLE_ID, mode="append"),
            data=encode_arrow_stream(pa.table({"id": pa.array([2], pa.int64())})),
            max_bytes=1 << 20,
            transaction_properties={"rask.operation": "insert"},
        )

    assert open_by_name(namespace, StorageOptions(), TABLE_ID).to_table().to_pydict() == {"id": [1]}
    assert exported.points("catalog.commit.attempts") == [
        ({"lance.catalog.writer": "catalog", "lance.catalog.operation": "insert", "lance.catalog.outcome": "gave_up"}, 1)
    ]
