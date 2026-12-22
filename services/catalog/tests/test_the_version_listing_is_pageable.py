"""The catalog pages `version/list` itself, because Lance's `dir` backend cannot.

The backend cuts the list at `limit`, answers no token and ignores the one it is given. A caller reads a missing token as
the end of the list and would miss the rest of the versions.
"""

import pathlib
from typing import Any

import lance
import lance_namespace as ln
import pyarrow as pa

from catalog.api import pagination
from catalog.api.v1.endpoints import versions as versions_ep
from catalog.services import table_claims
from lakehouse.database import Database
from lakehouse.records.control_root import ControlRoot
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table


def _table_with(version_count: int, database: Database, root: pathlib.Path) -> table_claims.DoorTable:
    """A table with `version_count` versions on a real `dir` namespace, as the listing door resolves it."""
    uri = str(root / "t.lance")
    lance.write_dataset(pa.table({"id": [1]}), uri)
    for value in range(2, version_count + 1):
        lance.write_dataset(pa.table({"id": [value]}), uri, mode="append")
    return door_table(
        ln.connect("dir", {"root": str(root)}),
        ControlRoot(control_root=str(root / "control")),
        ["t"],
        database=database,
    )


def _list(table: table_claims.DoorTable, **kwargs: Any) -> Any:
    return versions_ep.list_table_versions(id="t", table=table, so=StorageOptions(), **kwargs)


def test_descending_pages_downward_and_its_cursor_follows() -> None:
    page, token = pagination.paginate_versions([1, 2, 3, 4, 5], None, 2, descending=True)
    assert page == [5, 4]
    assert token == "4"
    nxt, _ = pagination.paginate_versions([1, 2, 3, 4, 5], "4", 2, descending=True)
    assert nxt == [3, 2], "a descending cursor that filtered upward would serve the same rows again"


def test_paging_twice_over_a_real_table_gets_different_rows(catalog_pool: Database, tmp_path: pathlib.Path) -> None:
    table = _table_with(7, catalog_pool, tmp_path)

    first = _list(table, limit=3)
    served = [v.version for v in (first.versions or [])]
    assert served == [1, 2, 3]
    assert first.page_token is not None, "a listing with four more versions behind it reported itself complete"

    second = _list(table, limit=3, page_token=first.page_token)
    assert [v.version for v in (second.versions or [])] == [4, 5, 6], "the second page repeated the first"

    third = _list(table, limit=3, page_token=second.page_token)
    assert [v.version for v in (third.versions or [])] == [7]
    assert third.page_token is None, "the last page must say so, or the caller pages forever"
