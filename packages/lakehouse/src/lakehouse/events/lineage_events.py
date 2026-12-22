"""rask's own OpenLineage facets, the uuids a dataset carries in them, and the identity of an event.

Emitters and readers of the lineage events both use these names. Clients read the same events by their published
contract, `docs/COMMIT-EVENTS.md` and `spec/facets/rask/`.
"""

import uuid
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict


#: The name of rask's facet schemas (`spec/facets/rask/`, each file's `$id`). OpenLineage wants a facet's `_schemaURL` to
#: be an immutable pointer, so a changed schema takes a new version.
RASK_FACET_SCHEMAS: Final = "urn:rask:facets:1.0.0"
LANCE_FACET_SCHEMA_URL: Final = f"{RASK_FACET_SCHEMAS}:RaskLanceFacet.json#/$defs/RaskLanceFacet"
AUTHOR_FACET_SCHEMA_URL: Final = f"{RASK_FACET_SCHEMAS}:RaskAuthorFacet.json#/$defs/RaskAuthorFacet"

#: The dataset and run facet that holds the ref an input was read on or a run wrote, and the table's and namespace's uuids.
LANCE_FACET: Final = "rask_lance"
#: The facet naming the verified subject a run was authored by, `{"name", "sub"}`. On a `DatasetEvent` it is a dataset
#: facet.
AUTHOR_FACET: Final = "rask_author"
_TABLE_UUID: Final = "tableUuid"
_NAMESPACE_UUID: Final = "namespaceUuid"


class DatasetUuids(BaseModel):
    """The uuids the catalog minted for a dataset's table and that table's namespace.

    A rename keeps the uuid, and another table may take the name. `None` for an external source, or where the uuid was
    not resolved.
    """

    model_config = ConfigDict(frozen=True)

    table_uuid: str | None = None
    namespace_uuid: str | None = None


def dataset_uuids(dataset: object) -> DatasetUuids:
    """The uuids an OpenLineage dataset's `rask_lance` facet carries.

    Never raises: a payload of another shape carries none.
    """
    facets = dataset.get("facets") if isinstance(dataset, dict) else None
    lance = facets.get(LANCE_FACET) if isinstance(facets, dict) else None
    lance = lance if isinstance(lance, dict) else {}

    def text(key: str) -> str | None:
        value = lance.get(key)
        return value if isinstance(value, str) and value else None

    return DatasetUuids(table_uuid=text(_TABLE_UUID), namespace_uuid=text(_NAMESPACE_UUID))


#: The UUID namespace a `DatasetEvent`'s identity is derived under. Changing it gives every event a new identity.
_STATIC_EVENT_NAMESPACE: Final = uuid.UUID("6f0d9bb2-3c47-5f1a-9b8e-4a2d1c7e5f30")


def static_event_id(*, producer: str, namespace: str, name: str, operation: str, event_time: str) -> str:
    """The identity of a `DatasetEvent`, which carries no run id, derived from its content.

    Every copy of one event gets the same id, so a relayed copy is recognised as the event already published.
    `event_time` keeps two like changes apart, such as a table dropped twice.
    """
    return str(uuid.uuid5(_STATIC_EVENT_NAMESPACE, f"{producer}|{namespace}|{name}|{operation}|{event_time}"))


def event_identity(event: Mapping[str, Any]) -> str:
    """The identity of one OpenLineage event: its run id, or for a `DatasetEvent` its `static_event_id`."""
    run = event.get("run")
    if isinstance(run, dict) and run.get("runId"):
        return str(run["runId"])
    dataset = event.get("dataset")
    dataset = dataset if isinstance(dataset, dict) else {}
    facets = dataset.get("facets")
    facets = facets if isinstance(facets, dict) else {}
    lance = facets.get(LANCE_FACET)
    lance = lance if isinstance(lance, dict) else {}
    return static_event_id(
        producer=str(event.get("producer") or ""),
        namespace=str(dataset.get("namespace") or ""),
        name=str(dataset.get("name") or ""),
        operation=str(lance.get("operation") or ""),
        event_time=str(event.get("eventTime") or ""),
    )


__all__ = [
    "AUTHOR_FACET",
    "AUTHOR_FACET_SCHEMA_URL",
    "LANCE_FACET",
    "LANCE_FACET_SCHEMA_URL",
    "RASK_FACET_SCHEMAS",
    "DatasetUuids",
    "dataset_uuids",
    "event_identity",
    "static_event_id",
]
