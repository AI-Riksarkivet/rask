"""Maintenance counts the estate's grants and has lost ones written back through two of the catalog's doors.

It holds no OpenFGA credential of its own: whoever may write one tuple there may write any, and could make itself an
owner. The caller here holds the `reconciler` role, as maintenance does. The estate root and the default warehouse are the
deployment's own and stand in no registry, so the census leaves them out.
"""

from typing import Any

from catalog.core.config import get_settings
from lakehouse.governed.fga_writes import TUPLES_PER_WRITE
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
        # A project that only names a warehouse has nobody to administer it, so it must not count as one that holds grants.
        ("warehouse:wh-a", "child", "project:adminless"),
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
    assert counts["warehouse"] == {"wh-a": 1, "wh-edgeless": 1}
    # A link to the default warehouse is reported though the warehouse itself is left out, or its namespaces would look lost.
    link = {"namespace:linked": ["warehouse:lance_catalog"]}
    assert (census.json()["parents"], census.json()["named_by"]) == (
        {**link, "warehouse:wh-a": ["project:acme"]},
        {**link, "warehouse:wh-a": ["project:adminless"]},
    )


def test_the_tenancy_rebuild_links_each_warehouse_its_record_names_and_none_that_no_record_names(
    governed_catalog: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
) -> None:
    """One more warehouse is asked for than OpenFGA takes the two tuples of in one Write."""
    catalog = governed_catalog
    settings = get_settings()
    catalog.store.write((catalog.person("mx"), "reconciler", settings.fga_root_object))
    asked = [f"wh-{number}" for number in range(TUPLES_PER_WRITE // 2 + 1)]
    for warehouse in asked:
        seeding.put_warehouse(catalog_database.url, {"id": warehouse, "bucket": f"bkt-{warehouse}", "project": "acme"})

    rebuilt = catalog.client.post("/management/v1/grants/tenancy/rebuild", json={"warehouses": [*asked, "wh-gone"]}, headers=catalog.bearer("mx"))

    assert rebuilt.status_code == 200, rebuilt.text
    links = [
        edge for warehouse in asked for edge in (("project:acme", "project", f"warehouse:{warehouse}"), (f"warehouse:{warehouse}", "child", "project:acme"))
    ]
    assert (rebuilt.json()["written"], list(rebuilt.json()["unjustified"]), set(links) <= catalog.store.tuples()) == (
        [" ".join(edge) for edge in links],
        ["wh-gone"],
        True,
    )
