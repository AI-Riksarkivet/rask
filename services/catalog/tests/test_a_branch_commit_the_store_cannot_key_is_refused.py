"""A door's commit on a branch whose listing the store does not answer is refused before it lands.

Driven against a real `dir` namespace and real pylance writes, because the claim is what the branch holds afterwards.
That an update or a delete naming a branch lands on that branch is held through the doors by
`tests/integration/test_a_write_event_names_the_commit_it_made.py`.
"""

from pathlib import Path

import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, ServiceUnavailableError, connect
from tables_by_name import open_by_name

from catalog.services.table_claims import DoorTable
from catalog.services.tables.creation import create_table
from catalog.services.tables.writes import update_table
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table, judged


lance = pytest.importorskip("lance")

from lance.dataset import Branches  # noqa: E402
from lance_namespace_urllib3_client.models.update_table_request import UpdateTableRequest  # noqa: E402


TABLE_ID = ["db", "rows"]
#: The stamp a door commits with ([[LH-497]]).
STAMP = {"rask.author": "alice", "rask.operation": "update"}
SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("label", pa.string())])
BRANCH = "staging"


def _table(ids: list[int], label: str) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "label": pa.array([label] * len(ids))}, schema=SCHEMA)


@pytest.fixture
def ns(tmp_path: Path, catalog_pool: Database):  # noqa: ANN201 — LanceNamespace is runtime-only
    root = str(tmp_path / "data")
    namespace = connect("dir", {"root": root})
    namespace.create_namespace(CreateNamespaceRequest(id=TABLE_ID[:-1]))
    registry = ControlRoot(control_root=str(tmp_path / "control"), storage_options={})
    create_table(
        namespace,
        StorageOptions(),
        TABLE_ID,
        table=_table([1, 2, 3], "main"),
        root=root,
        mode="create",
        control=registry,
        claims=judged(registry, catalog_pool),
        holder="$".join(TABLE_ID),
    )
    dataset = open_by_name(namespace, StorageOptions(), TABLE_ID)
    dataset.create_branch(BRANCH) if hasattr(dataset, "create_branch") else pytest.skip("pylance has no branch API here")
    return namespace


@pytest.fixture
def table(ns, tmp_path: Path, catalog_pool: Database) -> DoorTable:  # noqa: ANN001
    """The table as a door acts on it, resolved on ``ns``."""
    return door_table(ns, ControlRoot(control_root=str(tmp_path / "control")), TABLE_ID, database=catalog_pool)


def test_a_branch_commit_the_store_cannot_key_is_refused_before_it_lands(ns, table: DoorTable, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    """ADR 0187: a door's commit on a branch records its author under the branch's incarnation, read off the table's branch
    listing as a reconcile pass reads it. A listing the store does not answer refuses the commit 503 before it plans,
    rather than recording it under a key no pass reads."""

    def unanswered(_branches: object) -> dict[str, object]:
        # pylance's own text for a store that accepted the request and never answered (`lakehouse.problems.outage`).
        raise OSError("LanceError(IO): Error performing GET http://store/rows/_refs/branches/ in 3.0s - HTTP error: error sending request")

    monkeypatch.setattr(Branches, "list", unanswered)
    with pytest.raises(ServiceUnavailableError):
        update_table(table, StorageOptions(), UpdateTableRequest(id=TABLE_ID, branch=BRANCH, updates=[["label", "'edited'"]]), transaction_properties=STAMP)
    monkeypatch.undo()

    staging = open_by_name(ns, StorageOptions(), TABLE_ID, branch=BRANCH).to_table().column("label").to_pylist()
    assert staging == ["main", "main", "main"]
