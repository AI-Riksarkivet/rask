"""A caller finds tables by name, uuid, place and label across the estate, and counts what a warehouse holds.

The search (``GET /management/v1/tables``) reads the catalog's own table rows and judges each match on the uuid its
grants are held by, so a page answers only tables the caller may describe. A warehouse's statistics
(``GET /management/v1/warehouses/{id}/statistics``) count every table and namespace beneath it, those the caller may not
see included, behind the warehouse's describer rung, and name only the namespaces the caller may describe.

Against the catalog as deployed over real pylance, a loopback Dex signing callers in, a real OpenFGA deciding on a store of
the test's own and the catalog's real Postgres, in a registered warehouse of project ``acme``: alice administers the
project and owns everything in it, bob reads ``Orders`` alone, carol reads ``refunds`` alone, dave holds nothing.
"""

import base64
import json
from typing import Any, Final

import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.records.warehouse_records import WarehouseRecord
from tests.governed_catalog import ROWS, GovernedCatalog


WAREHOUSE: Final = "acme-bucket"
PROJECT: Final = "acme"
SALES, EU, HR = f"{WAREHOUSE}$sales", f"{WAREHOUSE}$sales$eu", f"{WAREHOUSE}$hr"
ORDERS, REFUNDS, ORDERS_EU, STAFF = f"{SALES}$Orders", f"{SALES}$refunds", f"{EU}$orders_eu", f"{HR}$staff"


@pytest.fixture
def warehouse(governed_catalog: GovernedCatalog) -> WarehouseRecord:
    """Warehouse ``WAREHOUSE`` of project ``PROJECT`` on its bucket, as its create door provisions one."""
    return governed_catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})


@pytest.fixture
def estate(governed_catalog: GovernedCatalog, warehouse: WarehouseRecord) -> GovernedCatalog:
    """Namespaces ``sales``, ``sales$eu`` and ``hr`` holding four tables, made by alice through the doors, ``refunds``
    carrying the label ``pii``; bob reads ``Orders`` and carol ``refunds``."""
    catalog, project = governed_catalog, f"project:{PROJECT}"
    catalog.store.write(
        (project, "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person("alice"), "admin", project),
        (catalog.person("alice"), "writer", f"warehouse:{WAREHOUSE}"),
    )
    for namespace in (SALES, EU, HR):
        catalog.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
    for table in (ORDERS, REFUNDS, ORDERS_EU, STAFF):
        catalog.ok(f"/v1/table/{table}/create", "alice", content=ROWS, headers={"content-type": ARROW_STREAM_MEDIA_TYPE})
    catalog.ok(f"/management/v1/projects/{PROJECT}/labels/define", "alice", json={"name": "pii", "scope": ["table"], "kind": "marker"})
    catalog.ok(f"/management/v1/table/{REFUNDS}/labels/set", "alice", json={"name": "pii"})
    catalog.store.write(
        (catalog.person("bob"), "reader", f"table:{catalog.uuid('table', ORDERS, 'alice')}"),
        (catalog.person("carol"), "reader", f"table:{catalog.uuid('table', REFUNDS, 'alice')}"),
    )
    return catalog


def _get(catalog: GovernedCatalog, path: str, user_id: str, **params: str) -> tuple[int, Any]:
    answer = catalog.client.get(path, params=params, headers=catalog.bearer(user_id))
    return answer.status_code, answer.json()


def _found(catalog: GovernedCatalog, user_id: str, **params: str) -> list[str]:
    status, body = _get(catalog, "/management/v1/tables", user_id, **params)
    assert status == 200, body
    return [table["name"] for table in body["tables"]]


def test_a_search_finds_by_name_uuid_place_and_label_and_answers_only_what_its_caller_may_see(estate: GovernedCatalog) -> None:
    staff = estate.uuid("table", STAFF, "alice")
    first_status, first = _get(estate, "/management/v1/tables", "alice", namespace=SALES, limit="2")
    rest = _found(estate, "alice", namespace=SALES, limit="2", page_token=first["page_token"])
    forged = base64.urlsafe_b64encode(json.dumps({"name": f"{SALES}\u0000", "uuid": staff}).encode()).decode()
    refused = [
        _get(estate, "/management/v1/tables", "alice", page_token="not-a-token")[0],
        _get(estate, "/management/v1/tables", "alice", page_token=forged)[0],
        _get(estate, "/management/v1/tables", "alice", q="x" * 256)[0],
    ]

    assert (
        _found(estate, "alice", q="ORDERS"),
        _found(estate, "bob", q="orders"),
        _found(estate, "carol", q="orders"),
        _found(estate, "dave", q="orders"),
        _found(estate, "alice", q=staff),
        _found(estate, "alice", warehouse=WAREHOUSE, label="pii"),
        _found(estate, "bob", label="pii"),
    ) == ([ORDERS, ORDERS_EU], [ORDERS], [], [], [STAFF], [REFUNDS], [])
    assert (first_status, [table["name"] for table in first["tables"]], rest) == (200, [ORDERS, ORDERS_EU], [REFUNDS])
    assert refused == [400, 400, 400]


def test_a_warehouses_statistics_count_what_it_holds_and_name_only_what_the_caller_may_describe(estate: GovernedCatalog) -> None:
    path = f"/management/v1/warehouses/{WAREHOUSE}/statistics"

    alice, bob = _get(estate, path, "alice"), _get(estate, path, "bob")
    bob_in_sales, bob_in_hr = _get(estate, path, "bob", namespace=SALES), _get(estate, path, "bob", namespace=HR)
    dave = _get(estate, path, "dave")

    everything = {"warehouse": WAREHOUSE, "tables": 4, "namespaces": 3}
    assert alice == (
        200,
        {
            **everything,
            "children": [{"namespace": HR, "tables": 1, "namespaces": 0}, {"namespace": SALES, "tables": 3, "namespaces": 1}],
        },
    )
    assert bob == (200, {**everything, "children": [{"namespace": SALES, "tables": 3, "namespaces": 1}]})
    assert bob_in_sales == (200, {"warehouse": WAREHOUSE, "namespace": SALES, "tables": 3, "namespaces": 1, "children": []})
    assert (bob_in_hr[0], bob_in_hr[1]["code"], dave[0], dave[1]["code"]) == (404, 1, 403, 15)
