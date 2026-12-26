"""What `docs/COMMIT-EVENTS.md` promises of an event and of the envelope it rides the bus in, as checks a live suite runs."""

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from bus import BusMessage
from commit_feed import author_sub, lance_facet, lineage_event, written
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from lakehouse.events.cloud_events import TRACE_ATTRIBUTES
from lakehouse.events.control_events import control_signer_role
from lakehouse.events.lineage_events import dataset_uuids, event_identity
from tests.unit.rask_facets import rask_facet_errors


_RELEASE: Final = os.environ.get("LANCE_E2E_RELEASE", "rask")
_SERVICE_ACCOUNT: Final = f"kubernetes~system:serviceaccount:{os.environ.get('LANCE_E2E_RELEASE_NAMESPACE', 'default')}:{_RELEASE}-sa"
#: The identity each service signs as: its ServiceAccount, as the cluster's issuer names it.
CATALOG_SIGNER: Final = f"{_SERVICE_ACCOUNT}-catalog"
MAINTENANCE_SIGNER: Final = f"{_SERVICE_ACCOUNT}-maintenance"

_REPO: Final = Path(__file__).resolve().parents[2]
_OPENLINEAGE: dict[str, Any] = json.loads((_REPO / "spec" / "openlineage" / "openlineage.io" / "spec" / "2-0-2" / "OpenLineage.json").read_text())
_SIGNATURE_FACET: dict[str, Any] = json.loads((_REPO / "spec" / "facets" / "rask" / "RaskSignatureRunFacet.json").read_text())
#: The facet schema refers to OpenLineage's `RunFacet` by its published URL, which this resolves to the copy in `spec/`.
_REGISTRY: Registry[Any] = Registry().with_resource(_OPENLINEAGE["$id"], Resource.from_contents(_OPENLINEAGE, default_specification=DRAFT202012))


def facets_of(event: dict[str, Any]) -> dict[str, Any]:
    """The facets that hold the author and the signature: the run's on a RunEvent, the dataset's on a DatasetEvent."""
    carrier = event.get("run") if "run" in event else event.get("dataset")
    facets = carrier.get("facets") if isinstance(carrier, dict) else None
    return facets if isinstance(facets, dict) else {}


def tables_of(event: dict[str, Any]) -> set[str]:
    """The tables an OpenLineage event says it wrote."""
    names = (dataset.get("name") for dataset in written(event))
    return {name for name in names if isinstance(name, str)}


def uuids_named(event: dict[str, Any]) -> dict[str, str | None]:
    """Each table an OpenLineage event says it wrote, with the uuid the event gives for it."""
    return {str(dataset.get("name")): dataset_uuids(dataset).table_uuid for dataset in written(event)}


def commit_of(row: dict[str, Any]) -> tuple[str, str, int | None]:
    """`(table, operation, version)` of a feed row. A change that commits no data names no version."""
    facet = lance_facet(row)
    return (str(written(lineage_event(row))[0]["name"]), str(facet.get("operation")), facet.get("version"))


def stamp_of(event: dict[str, Any]) -> dict[str, str | None]:
    """Who a lineage event names: its author, the identity that signed it, and the person that identity signed for."""
    signature = facets_of(event).get("rask_signature") or {}
    return {"author": author_sub(event), "signer": signature.get("identity"), "for": signature.get("onBehalfOf")}


def _openlineage_errors(event: dict[str, Any]) -> list[str]:
    definition = "RunEvent" if "run" in event else "DatasetEvent"
    root = {"$ref": f"#/$defs/{definition}", "$defs": _OPENLINEAGE["$defs"], "$id": _OPENLINEAGE["$id"]}
    return [f"{definition}: {error.message}" for error in Draft202012Validator(root, format_checker=FormatChecker()).iter_errors(event)]


def _signature_facet_errors(event: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(_SIGNATURE_FACET, registry=_REGISTRY, format_checker=FormatChecker())
    return [f"rask_signature: {error.message}" for error in validator.iter_errors(facets_of(event))]


def lineage_errors(event: dict[str, Any]) -> list[str]:
    """How a lineage event breaks OpenLineage's schema or the lakehouse's own facets'. It checks no signature's bytes."""
    return _openlineage_errors(event) + _signature_facet_errors(event) + rask_facet_errors(event)


def _instant(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def _envelope_of(event: dict[str, Any]) -> dict[str, Any]:
    """The CloudEvent attributes that `docs/COMMIT-EVENTS.md` § The envelope on the bus gives for `event`."""
    if "action" in event:
        return {
            "id": event["event_id"],
            "source": f"rask/{control_signer_role(event['action'])}",
            "type": f"rask.catalog.control.{event['action']}.v1",
            "subject": event["object_id"] or None,
            "time": _instant(event["occurred_at"]),
        }
    state = event.get("eventType", "COMPLETE")
    datasets = written(event)
    uuid = dataset_uuids(datasets[0]).table_uuid if len(datasets) == 1 else None
    return {
        "id": f"{event_identity(event)}@{state}",
        "source": event["producer"],
        "type": f"rask.lineage.run.{state.lower()}.v1" if "run" in event else "rask.lineage.dataset.v1",
        "subject": f"table:{uuid}" if uuid else None,
        "time": _instant(event["eventTime"]),
        "dataschema": event["schemaURL"],
    }


def envelope_errors(message: BusMessage) -> list[str]:
    """How the stored message differs from the envelope its contract gives, in attributes, content type and message id."""
    carried = message.envelope | {"time": _instant(message.envelope.get("time"))}
    expected = _envelope_of(message.event) | {"specversion": "1.0", "datacontenttype": "application/json"}
    errors = [f"{name} is {carried.get(name)!r}, not {value!r}" for name, value in expected.items() if carried.get(name) != value]
    if added := sorted(set(carried) - set(expected) - {"data"} - set(TRACE_ATTRIBUTES)):
        errors.append(f"carries {added}, which the envelope's contract does not write")
    if message.headers.get("Content-Type") != "application/cloudevents+json":
        errors.append(f"stored as {message.headers.get('Content-Type')!r}, not as a structured CloudEvent")
    if message.headers.get("Nats-Msg-Id") != carried.get("id"):
        errors.append(f"stored under Nats-Msg-Id {message.headers.get('Nats-Msg-Id')!r}, not its id {carried.get('id')!r}")
    return errors
