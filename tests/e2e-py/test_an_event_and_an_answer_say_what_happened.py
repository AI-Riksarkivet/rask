"""An event names the tenant it is about at any depth, and a query's probe range is served ([[LH-573]], audit C3;
[[LH-595]]).

- C3: the create event of a table three segments deep (`<namespace>$<child>$t`) carries its project, as an insert's does:
  an event that names no tenant reaches no watcher (`docs/COMMIT-EVENTS.md` § Telling people). Read off the catalog's
  commit feed, as any follower reads it.
- A query naming `minimum_nprobes`, which the spec declares (`lance_docs/ns_catalog/spec.yaml` QueryTableRequest), is
  answered with its rows.
"""

from collections.abc import Iterator
from typing import Any

import pyarrow as pa
import pytest
from byo_scenario import CATALOG, DEX, ok
from commit_feed import Cursor, follow, head, lance_facet
from scratch_tenant import Tenant, provisioned

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (CATALOG and DEX), reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"),
]


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("said", grants=())


def _create(tenant: Tenant, table: str, rows: pa.Table) -> None:
    ok(
        tenant.admin.http.post(
            f"{CATALOG}/v1/table/{table}/create", data=encode_arrow_stream(rows), headers={"content-type": ARROW_STREAM_MEDIA_TYPE}, timeout=60
        )
    )
    tenant.tables.append(table)


def _recorded_create(tenant: Tenant, table: str, *, since: Cursor) -> dict[str, Any]:
    """The `rask_lance` facet of the create event the commit feed serves for ``table``, followed from ``since``, the head
    taken before the create, once it is announced."""

    def created(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [lance_facet(row) for row in rows if lance_facet(row).get("operation") == "create_table"]

    rows, _ = follow(tenant.admin, since=since, table=table, until=lambda rows: bool(created(rows)))
    return created(rows)[0]


def test_a_tables_create_event_names_its_project_three_segments_deep(tenant: Tenant) -> None:
    child = f"{tenant.namespace}$child"
    ok(tenant.admin.http.post(f"{CATALOG}/v1/namespace/{child}/create", json={}, timeout=60))
    table = f"{child}$t"
    since = head(tenant.admin)

    _create(tenant, table, pa.table({"id": pa.array([1, 2, 3], pa.int64())}))

    created = _recorded_create(tenant, table, since=since)
    assert created.get("project") == tenant.project, f"the create event of {table} named the project {created.get('project')!r}: {created}"


def test_a_query_naming_its_probe_range_is_answered(tenant: Tenant) -> None:
    table = f"{tenant.namespace}$vectors"
    vectors = pa.FixedSizeListArray.from_arrays(pa.array([0.0, 1.0, 1.0, 0.0], pa.float32()), 2)
    _create(tenant, table, pa.table({"id": pa.array([1, 2], pa.int64()), "vec": vectors}))
    query = {"k": 1, "vector": {"single_vector": [0.0, 1.0]}, "vector_column": "vec", "minimum_nprobes": 1}

    answered = tenant.admin.http.post(f"{CATALOG}/v1/table/{table}/query", json=query, timeout=60)

    assert answered.status_code == 200, answered.text[:300]
    assert pa.ipc.open_file(answered.content).read_all()["id"].to_pylist() == [1]
