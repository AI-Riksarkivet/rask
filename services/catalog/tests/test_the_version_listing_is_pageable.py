"""`version/list` took a `page_token`, forwarded it, and served the same rows regardless.

MEASURED AGAINST THE REAL BACKEND 2026-09-13, driven rather than read. A `dir` namespace over a table
with seven versions:

    no limit    -> [1, 2, 3, 4, 5, 6, 7]   page_token None
    limit=3     -> [1, 2, 3]               page_token None
    limit=2, page_token="3" -> [1, 2]      page_token None

So the backend truncates at `limit` and hands back NO continuation, and the token it is given changes
nothing. The catalog's own surface is spec-correct — `lance_docs/ns_catalog/catalog/rest/index.md` § ListTableVersions puts
`page_token` and `limit` on the query string and `ListTableVersionsResponse` carries `page_token` — and
the handler forwarded both faithfully. The lie was one layer down, and forwarding it made the door
repeat it.

WHAT THAT COSTS A SPEC CLIENT, and it is worse than looping. A caller asking for `limit=3` on a
seven-version table is served three rows and told the listing is COMPLETE, because a `None` token means
"that was everything". It does not page forever; it stops early and silently, having seen three of
seven. A slice that reports neither a total nor a continuation is truncation wearing pagination's clothes.

THE FIX IS THE HELPER THIS SERVICE ALREADY SHIPS, one layer up from the backend that cannot page.
`catalog.core.pagination` states the pattern in its own docstring: "the native call is always made
unpaginated, so no upstream cursor can ride through by accident". The version list is the same shape
with an integer key and an order that `descending` may flip, so it gets a sibling keyset rather than a
second cursor implementation that can drift from the first.
"""

import pathlib
import tempfile
from typing import Any

import lance
import lance_namespace as ln
import pyarrow as pa

from catalog.api import pagination
from catalog.api.v1.endpoints import versions as versions_ep
from catalog.services import table_claims
from lakehouse.database import Database
from lakehouse.records.location_claims import ClaimStore
from lakehouse.storage.options import StorageOptions
from tests.door_tables import door_table


def _table_with(version_count: int, database: Database) -> table_claims.DoorTable:
    """A table with ``version_count`` versions on a real `dir` namespace, as the listing door resolves it."""
    root = tempfile.mkdtemp()
    uri = str(pathlib.Path(root) / "t.lance")
    lance.write_dataset(pa.table({"id": [1]}), uri)
    for value in range(2, version_count + 1):
        lance.write_dataset(pa.table({"id": [value]}), uri, mode="append")
    return door_table(
        ln.connect("dir", {"root": root}),
        ClaimStore(control_root=str(pathlib.Path(root) / "control")),
        ["t"],
        announces=lambda _operation: True,
        database=database,
    )


def _list(table: table_claims.DoorTable, **kwargs: Any) -> Any:
    return versions_ep.list_table_versions(id="t", table=table, so=StorageOptions(), **kwargs)


def test_descending_pages_downward_and_its_cursor_follows() -> None:
    """`descending` is a spec query param, so the cursor has to mean "after" in the ORDER SERVED."""
    page, token = pagination.paginate_versions([1, 2, 3, 4, 5], None, 2, descending=True)
    assert page == [5, 4]
    assert token == "4"
    nxt, _ = pagination.paginate_versions([1, 2, 3, 4, 5], "4", 2, descending=True)
    assert nxt == [3, 2], "a descending cursor that filtered upward would serve the same rows again"


def test_paging_twice_over_a_real_table_gets_different_rows(catalog_pool: Database) -> None:
    """THE GATE, and the test this row asked for. Driven against the `dir` backend, not a double."""
    table = _table_with(7, catalog_pool)

    first = _list(table, limit=3)
    served = [v.version for v in (first.versions or [])]
    assert served == [1, 2, 3]
    assert first.page_token is not None, "a listing with four more versions behind it reported itself complete"

    second = _list(table, limit=3, page_token=first.page_token)
    assert [v.version for v in (second.versions or [])] == [4, 5, 6], "the second page repeated the first"

    third = _list(table, limit=3, page_token=second.page_token)
    assert [v.version for v in (third.versions or [])] == [7]
    assert third.page_token is None, "the last page must say so, or the caller pages forever"
