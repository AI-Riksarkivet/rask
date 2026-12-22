"""An OpenLineage dataset stamped with the uuids of its table and namespace, as the lakehouse's emitters stamp one."""

from typing import Any

from lakehouse.events.lineage_events import LANCE_FACET, DatasetUuids
from lakehouse.events.openlineage import dataset_lance_facet, wire


def with_dataset_uuids(dataset: dict[str, Any], uuids: DatasetUuids, *, producer: str) -> dict[str, Any]:
    """A copy of `dataset` with the `rask_lance` facet an emitter builds for `uuids`."""
    facet = dataset_lance_facet(producer, uuids)
    if facet is None:
        return dataset
    return {**dataset, "facets": {**dataset.get("facets", {}), LANCE_FACET: wire(facet)}}
