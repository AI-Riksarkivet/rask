"""A catalog write says which catalog governs the dataset and that the dataset is a table.

Without the `catalog` facet, two estates writing `bronze$events` are one node in a shared lineage graph.
"""

from typing import Any

from lakehouse.events.openlineage import CATALOG_FRAMEWORK, catalog_facet, table_type_facet, wire


_PRODUCER = "https://example.invalid/catalog"


def _facet(**over: Any) -> dict[str, Any] | None:
    """The facet as an event carries it, or `None` where the catalog renders none."""
    args = {"impl": "dir", "name": "lance-catalog", "warehouse_uri": "s3://lance-catalog", **over}
    facet = catalog_facet(_PRODUCER, **args)
    return wire(facet) if facet is not None else None


def test_the_catalog_names_itself() -> None:
    facet = _facet()

    assert facet is not None
    assert facet["framework"] == CATALOG_FRAMEWORK == "lance"
    assert facet["type"] == "dir"
    assert facet["name"] == "lance-catalog"
    assert facet["warehouseUri"] == "s3://lance-catalog"


def test_an_unnamed_catalog_renders_no_facet() -> None:
    """A consumer joins on `type` and `name`, so a blank one would merge every unnamed catalog into a single node."""
    assert _facet(name="") is None
    assert _facet(impl="") is None


def test_the_warehouse_uri_is_optional() -> None:
    """An estate that does not publish where its bytes live omits the key: a consumer would show an empty string as a location."""
    facet = _facet(warehouse_uri="")

    assert facet is not None
    assert "warehouseUri" not in facet


def test_a_governed_dataset_is_a_table() -> None:
    assert wire(table_type_facet(_PRODUCER))["datasetType"] == "TABLE"
