"""The schema-metadata write answers the table's map without the internal `lineage.*` keys ([[LH-019]]).

Every body the door takes is written through `tables.schema.update_schema_metadata`, on the handle opened at the door's
location ([[LH-530]]), and pylance's `update_schema_metadata` answers the whole map, internal keys included (measured
on pylance 11.0.0 with `lineage.run_id` planted on the table: the native op answered `{'lineage.run_id': 'r-123',
'owner': …}`).

WHY A LEAK HERE IS NOT COSMETIC. `lineage.*` are the coordinates that make the Lance file self-describing, and the
read twin exists precisely to keep them out of the Table Properties editor. A caller that saw them through the write
door would show them as user properties — and the map a caller holds is the map it saves back, which is the one shape
`update_schema_metadata` documents as unable to destroy them only because it MERGES.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, connect

from catalog.services.table_claims import DoorTable
from catalog.services.tables import creation, schema
from lakehouse.database import Database
from lakehouse.records import base_registry
from lakehouse.records.location_claims import ClaimStore
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged_at


lance = pytest.importorskip("lance")

TABLE_ID = ["db", "rows"]
#: The stamp a door commits with ([[LH-497]]).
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
        registry=base_registry.BaseRegistry(control_root=str(tmp_path / "control"), storage_options={}),
        claims=judged_at(base_registry.BaseRegistry(control_root=str(tmp_path / "control"), storage_options={}), catalog_pool),
        holder="$".join(TABLE_ID),
    )
    schema.update_schema_metadata(
        door_table(namespace, ClaimStore(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool),
        StorageOptions(),
        {INTERNAL: "r-123"},
        transaction_properties=STAMP,
    )
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on ``ns``."""
    return door_table(ns, ClaimStore(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_the_write_answers_the_map_without_the_internal_key(table: DoorTable) -> None:
    answer, _ = schema.update_schema_metadata(table, StorageOptions(), {"owner": "bob"}, transaction_properties=STAMP)

    assert answer == {"owner": "bob"}, f"the write answered the internal key, or lost the caller's: {answer}"
