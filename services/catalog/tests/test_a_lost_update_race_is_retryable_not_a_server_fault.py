"""A delete that loses its race is planned again on the version that won.

Another writer commits between the door's open and Lance's staging. Lance's own delete then exhausts its retries against
the stale plan, which the door must read as a lost race.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, UpdateTableRequest, connect
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from catalog.services.table_claims import DoorTable
from catalog.services.tables.commits import captured, commit_stamped
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import update_table
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


TABLE_ID = ["db", "rows"]
#: The stamp a door commits with.
STAMP = {"rask.author": "alice", "rask.operation": "update"}
SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("v", pa.int64())])


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    namespace = connect("dir", {"root": str(tmp_path / "data")})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=pa.table({"id": pa.array([1, 2, 3], pa.int64()), "v": pa.array([0, 0, 0], pa.int64())}, schema=SCHEMA),
        root=str(tmp_path / "data"),
        mode="create",
        claims=judged(ControlRoot(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on `ns`."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_a_delete_planned_on_a_version_another_writer_passed_plans_again_and_lands(table: DoorTable, spans: InMemorySpanExporter) -> None:
    """The plan that came too late is a lost race in the trace too, and no failure."""
    opened = table.open(StorageOptions())
    update_table(table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, updates=[["v", "7"]]), transaction_properties=STAMP)

    committed = commit_stamped(
        table,
        StorageOptions(),
        {**STAMP, "rask.operation": "delete"},
        plan=captured(table, StorageOptions(), lambda handle: handle.delete("id = 1"), branch=None),
        opened=opened,
    )

    landed = table.open(StorageOptions()).to_table()
    assert (committed.version, sorted(landed.column("id").to_pylist()), set(landed.column("v").to_pylist())) == (3, [2, 3], {7})
    planned = [span for span in spans.get_finished_spans() if span.name == "catalog.write delete"]
    assert [((span.attributes or {})["lance.catalog.attempt"], span.status.status_code) for span in planned] == [(1, StatusCode.UNSET), (2, StatusCode.UNSET)]
