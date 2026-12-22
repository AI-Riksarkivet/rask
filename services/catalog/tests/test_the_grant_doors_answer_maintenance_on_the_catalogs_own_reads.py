"""Maintenance counts the estate's grants and has lost ones written back through two of the catalog's doors.

It holds no OpenFGA credential of its own: whoever may write one tuple there may write any, and could make itself an
owner. The caller here holds the `reconciler` role, as maintenance does. The estate root and the default warehouse are the
deployment's own and stand in no registry, so the census leaves them out.
"""

from typing import Any

from catalog.core.config import get_settings
from tests import seeding
from tests.postgres_server import PostgresDatabase


def test_the_census_counts_each_objects_grants_and_leaves_out_the_deployments_own(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog = governed_catalog
    root = get_settings().fga_root_object
    catalog.store.write(
        (catalog.person("mx"), "reconciler", root),
        (catalog.person("alice"), "admin", "project:acme"),
        (catalog.person("alice"), "owner", "warehouse:lance_catalog"),
        ("project:acme", "project", "warehouse:wh-a"),
        (catalog.person("alice"), "owner", "warehouse:wh-edgeless"),
        ("warehouse:lance_catalog", "parent", "namespace:linked"),
        ("namespace:linked", "child", "warehouse:lance_catalog"),
    )

    census = catalog.client.get("/management/v1/grants/census", headers=catalog.bearer("mx"))

    assert census.status_code == 200, census.text
    counts = census.json()["counts_by_type"]
    root_type, _, root_id = root.partition(":")
    assert (census.json()["enabled"], counts.get("project"), root_id in counts.get(root_type, {}), "lance_catalog" in counts.get("warehouse", {})) == (
        True,
        {"acme": 1},
        False,
        False,
    ), counts
    assert (counts["warehouse"], census.json()["tenanted_warehouses"]) == ({"wh-a": 1, "wh-edgeless": 1}, ["wh-a"])
    # A link to the default warehouse is reported though the warehouse itself is left out, or its namespaces would look lost.
    link = {"namespace:linked": ["warehouse:lance_catalog"]}
    assert (census.json()["parents"], census.json()["named_by"]) == (link, link)


def test_the_tenancy_rebuild_writes_the_edge_a_warehouses_record_names_and_none_for_a_warehouse_no_record_names(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
) -> None:
    catalog = governed_catalog
    settings = get_settings()
    catalog.store.write((catalog.person("mx"), "reconciler", settings.fga_root_object))
    seeding.put_warehouse(catalog_database.url, {"id": "wh-a", "bucket": "bkt-a", "project": "acme"})

    rebuilt = catalog.client.post("/management/v1/grants/tenancy/rebuild", json={"warehouses": ["wh-a", "wh-gone"]}, headers=catalog.bearer("mx"))

    assert rebuilt.status_code == 200, rebuilt.text
    assert (rebuilt.json()["written"], list(rebuilt.json()["unjustified"]), ("project:acme", "project", "warehouse:wh-a") in catalog.store.tuples()) == (
        ["project:acme project warehouse:wh-a"],
        ["wh-gone"],
        True,
    )
