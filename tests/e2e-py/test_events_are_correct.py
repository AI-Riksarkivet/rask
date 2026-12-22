"""The events one run of the shared scenario causes, as the bus stored them and as the catalog's feeds serve them.

The commit feed reads the stream by sequence. A message the stream has taken is within reach of a read up to the feed's
head, so an event missing from such a read was left out by the feed, and is no delivery still on its way.
"""

import copy
import json
import os
import time
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import bus
import byo_scenario as scenario
import pytest
from bus import BusMessage
from byo_scenario import Identity, ScenarioRun, Tenant
from commit_feed import head, lance_facet, lineage_event, read_forward, written
from correctness import feed_of, uuids_of
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from lakehouse.events.control_events import CatalogControlEvent, control_signer_role
from lakehouse.events.lineage_events import dataset_uuids, event_identity
from lakehouse.governed.fga_ids import user_object
from tests.unit.rask_facets import rask_facet_errors


RELEASE = os.environ.get("LANCE_E2E_RELEASE", "rask")
RELEASE_NAMESPACE = os.environ.get("LANCE_E2E_RELEASE_NAMESPACE", "default")
#: The identity the catalog signs as: its ServiceAccount, as the cluster's issuer names it.
CATALOG_SIGNER = f"kubernetes~system:serviceaccount:{RELEASE_NAMESPACE}:{RELEASE}-sa-catalog"

LINEAGE_TOPIC = "lineage.events.v1"
CONTROL_TOPIC = "catalog.control.v1"

_REPO = Path(__file__).resolve().parents[2]
_OPENLINEAGE: dict[str, Any] = json.loads((_REPO / "spec" / "openlineage" / "openlineage.io" / "spec" / "2-0-2" / "OpenLineage.json").read_text())
_SIGNATURE_FACET: dict[str, Any] = json.loads((_REPO / "spec" / "facets" / "rask" / "RaskSignatureRunFacet.json").read_text())
#: The facet schema refers to OpenLineage's `RunFacet` by its published URL, which this resolves to the copy in `spec/`.
_REGISTRY: Registry[Any] = Registry().with_resource(_OPENLINEAGE["$id"], Resource.from_contents(_OPENLINEAGE, default_specification=DRAFT202012))

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


class Captured(BaseModel):
    """What the scenario caused: the commit feed's rows about its two tables, and its messages as the bus stored them."""

    feed: list[dict[str, Any]]
    lineage: list[BusMessage]
    control: list[BusMessage]


class Redelivery(BaseModel):
    """An event published a second time: the ids the commit feed then served it under, and the id it was first stored under."""

    served: list[str]
    stored_id: str


class Forgeries(BaseModel):
    """The forged run's rows in the commit feed, and the forged control event's in the catalog's control feed."""

    recorded: list[int]
    kept: list[str]


def _kept_by_the_catalog(admin: Identity, *, forged: str, marker: str) -> list[str]:
    """The forged control event's rows in the catalog's control feed, read once the feed shows `marker`'s creation.

    `marker` is a namespace created after the forgery was published. The catalog reads the stream in order, so by then it
    has judged the forgery. A catalog that refused every event would never show the marker, and the wait would fail.
    """
    deadline = time.monotonic() + scenario.SETTLE_SECONDS
    while True:
        events = scenario.ok(admin.http.get(f"{scenario.CATALOG}/management/v1/events", params={"since": 0}, timeout=30))["events"]
        if any(event.get("action") == "namespace_created" and event.get("object_name") == marker for event in events):
            return [str(event["event_id"]) for event in events if event.get("event_id") == forged]
        assert time.monotonic() < deadline, f"the catalog's control feed never showed {marker}'s creation within {scenario.SETTLE_SECONDS:.0f} s"
        time.sleep(2)


def _facets(event: dict[str, Any]) -> dict[str, Any]:
    """The facets that hold the author and the signature: the run's on a RunEvent, the dataset's on a DatasetEvent."""
    carrier = event.get("run") if "run" in event else event.get("dataset")
    facets = carrier.get("facets") if isinstance(carrier, dict) else None
    return facets if isinstance(facets, dict) else {}


def _tables_of(event: dict[str, Any]) -> set[str]:
    """The tables an OpenLineage event says it wrote."""
    names = (dataset.get("name") for dataset in written(event))
    return {name for name in names if isinstance(name, str)}


def _uuids_named(event: dict[str, Any]) -> dict[str, str | None]:
    """Each table an OpenLineage event says it wrote, with the uuid the event gives for it."""
    return {str(dataset.get("name")): dataset_uuids(dataset).table_uuid for dataset in written(event)}


def _commit(row: dict[str, Any]) -> tuple[str, str, int | None]:
    """`(table, operation, version)` of a feed row. A change that commits no data names no version."""
    facet = lance_facet(row)
    return (str(written(lineage_event(row))[0]["name"]), str(facet.get("operation")), facet.get("version"))


def _openlineage_errors(event: dict[str, Any]) -> list[str]:
    definition = "RunEvent" if "run" in event else "DatasetEvent"
    root = {"$ref": f"#/$defs/{definition}", "$defs": _OPENLINEAGE["$defs"], "$id": _OPENLINEAGE["$id"]}
    return [f"{definition}: {error.message}" for error in Draft202012Validator(root, format_checker=FormatChecker()).iter_errors(event)]


def _signature_facet_errors(event: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(_SIGNATURE_FACET, registry=_REGISTRY, format_checker=FormatChecker())
    return [f"rask_signature: {error.message}" for error in validator.iter_errors(_facets(event))]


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


#: The attributes an envelope may carry beside the contract's: its trace context.
_TRACE_ATTRIBUTES = frozenset({"traceparent", "tracestate"})


def _envelope_errors(message: BusMessage) -> list[str]:
    """How the stored message differs from the envelope its contract gives, in attributes, content type and message id."""
    carried = message.envelope | {"time": _instant(message.envelope.get("time"))}
    expected = _envelope_of(message.event) | {"specversion": "1.0", "datacontenttype": "application/json"}
    errors = [f"{name} is {carried.get(name)!r}, not {value!r}" for name, value in expected.items() if carried.get(name) != value]
    if added := sorted(set(carried) - set(expected) - {"data"} - _TRACE_ATTRIBUTES):
        errors.append(f"carries {added}, which the envelope's contract does not write")
    if message.headers.get("Content-Type") != "application/cloudevents+json":
        errors.append(f"stored as {message.headers.get('Content-Type')!r}, not as a structured CloudEvent")
    if message.headers.get("Nats-Msg-Id") != carried.get("id"):
        errors.append(f"stored under Nats-Msg-Id {message.headers.get('Nats-Msg-Id')!r}, not its id {carried.get('id')!r}")
    return errors


def _forged(message: BusMessage, event: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """`message`'s envelope carrying `event` under a new id, and that id."""
    envelope_id = str(uuid.uuid4())
    return {**message.envelope, "id": envelope_id, "data": event}, envelope_id


def _named(event: dict[str, Any]) -> str:
    """What a control event is about: a table or namespace by its name, anything else by its id (`project:<id>`)."""
    return str(event.get("object_name") or event.get("object_id"))


def _of_the_scenario(tenant: Tenant, name: str) -> bool:
    """Whether `name` is the tenant's project or warehouse, or its raw or cleaned namespace or anything in them.

    Other modules make objects in the same warehouse, so a name that begins with the project's id need not be the
    scenario's.
    """
    return name in {f"project:{tenant.project}", f"warehouse:{tenant.project}"} or any(
        name == namespace or name.startswith(f"{namespace}$") for namespace in (tenant.raw, tenant.cleaned)
    )


def _grants_to(captured: Captured, person: Identity) -> list[BusMessage]:
    """The `grant_added` messages that name `person` as the one granted to."""
    subject = user_object(person.principal)
    return [
        message for message in captured.control if message.event.get("action") == "grant_added" and (message.event.get("extra") or {}).get("subject") == subject
    ]


@pytest.fixture(scope="module")
def captured(byo_tenant: Tenant, byo_run: ScenarioRun) -> Captured:
    tables = {byo_run.raw_table, byo_run.cleaned_table}
    lineage = [message for message in bus.messages_since("LINEAGE", byo_tenant.created_at) if _tables_of(message.event) & tables]
    control = [message for message in bus.messages_since("CATALOG_CONTROL", byo_tenant.created_at) if _of_the_scenario(byo_tenant, _named(message.event))]
    return Captured(feed=feed_of(byo_tenant.pipeline, byo_run), lineage=lineage, control=control)


@pytest.fixture(scope="module")
def redelivery(captured: Captured, byo_tenant: Tenant, byo_run: ScenarioRun) -> Redelivery:
    """Cleaned's insert published again as the bus stored it, with its signature and its envelope id.

    It is sent without a `Nats-Msg-Id`, on which the stream would drop it as a duplicate.
    """
    pipeline = byo_tenant.pipeline
    insert = [row for row in captured.feed if _commit(row) == (byo_run.cleaned_table, "insert", 2)]
    assert len(insert) == 1, f"the feed holds {len(insert)} rows for cleaned's insert"
    identity = event_identity(lineage_event(insert[0]))
    stored = [message for message in captured.lineage if event_identity(message.event) == identity]
    assert len(stored) == 1, f"the bus holds {len(stored)} messages for cleaned's insert"

    cursor = head(pipeline)
    bus.publish(LINEAGE_TOPIC, stored[0].envelope, msg_id=None)
    landed = read_forward(pipeline, since=cursor, table=byo_run.cleaned_table)
    return Redelivery(
        served=[str(row["event"]["id"]) for row in landed if event_identity(lineage_event(row)) == identity], stored_id=str(stored[0].envelope["id"])
    )


@pytest.fixture(scope="module")
def forgeries(captured: Captured, byo_tenant: Tenant, byo_run: ScenarioRun) -> Forgeries:
    """A copy of a real insert and of a real grant, each published with the catalog's signature removed.

    Each has a new id, so the stream cannot drop it as a duplicate.
    """
    pipeline = byo_tenant.pipeline
    insert = [
        message
        for message in captured.lineage
        if _tables_of(message.event) == {byo_run.cleaned_table} and _facets(message.event).get("rask_lance", {}).get("operation") == "insert"
    ]
    grant = next((message for message in _grants_to(captured, pipeline) if _named(message.event) == byo_tenant.raw), None)
    assert insert and grant, "the capture holds no cleaned insert or no grant to the pipeline to forge"

    forged_run = str(uuid.uuid4())
    run_event = copy.deepcopy(insert[0].event)
    run_event["run"]["runId"] = forged_run
    del run_event["run"]["facets"]["rask_signature"]
    forged_grant = uuid.uuid4().hex
    control_event = {key: value for key, value in grant.event.items() if key != "rask_signature"} | {"event_id": forged_grant}

    cursor = head(pipeline)
    lineage_envelope, lineage_id = _forged(insert[0], run_event)
    control_envelope, control_id = _forged(grant, control_event)
    bus.publish(LINEAGE_TOPIC, lineage_envelope, msg_id=lineage_id)
    bus.publish(CONTROL_TOPIC, control_envelope, msg_id=control_id)
    marker = f"{byo_tenant.project}$marker"
    scenario.ok(byo_tenant.admin.http.post(f"{scenario.CATALOG}/v1/namespace/{marker}/create", json={}))
    kept = _kept_by_the_catalog(byo_tenant.admin, forged=forged_grant, marker=marker)
    return Forgeries(
        recorded=[
            int(row["seq"]) for row in read_forward(pipeline, since=cursor, table=byo_run.cleaned_table) if event_identity(lineage_event(row)) == forged_run
        ],
        kept=kept,
    )


def test_every_event_is_the_shape_its_contract_writes(captured: Captured) -> None:
    published = [(f"bus {message.stream} #{message.seq}", message.event) for message in captured.lineage]
    served = [(f"feed #{row['seq']}", lineage_event(row)) for row in captured.feed]
    errors = [
        f"{where}: {error}"
        for where, event in published + served
        for error in _openlineage_errors(event) + _signature_facet_errors(event) + rask_facet_errors(event)
    ]
    for message in captured.control:
        try:
            CatalogControlEvent.model_validate_json(json.dumps(message.event), strict=True)
        except ValidationError as exc:
            errors.append(f"bus {message.stream} #{message.seq}: {exc}")
    errors += [f"bus {message.stream} #{message.seq}: {error}" for message in captured.lineage + captured.control for error in _envelope_errors(message)]

    assert published and served and captured.control, "the capture holds no event to judge"
    assert errors == []


def test_the_catalog_announced_each_event_as_the_person_who_called_its_door(captured: Captured, byo_tenant: Tenant) -> None:
    """The pipeline made every commit, so each lineage event names it as author, and the catalog signed for it."""
    pipeline = byo_tenant.pipeline.principal
    people = {f"user:{identity.principal}" for identity in (byo_tenant.admin, byo_tenant.pipeline, byo_tenant.consumer)}

    def stamp(event: dict[str, Any], project: object) -> dict[str, object]:
        facets = _facets(event)
        signature = facets.get("rask_signature") or {}
        return {
            "author": (facets.get("rask_author") or {}).get("sub"),
            "project": project,
            "signer": signature.get("identity"),
            "for": signature.get("onBehalfOf"),
        }

    expected = {"author": pipeline, "project": byo_tenant.project, "signer": CATALOG_SIGNER, "for": pipeline}
    recorded = {row["seq"]: stamp(lineage_event(row), lance_facet(row).get("project")) for row in captured.feed}
    announced = {
        message.seq: (
            message.event.get("actor") in people,
            (message.event.get("rask_signature") or {}).get("identity"),
            (message.event.get("rask_signature") or {}).get("onBehalfOf"),
        )
        for message in captured.control
    }

    assert recorded == {row["seq"]: expected for row in captured.feed}
    assert announced == {message.seq: (True, CATALOG_SIGNER, message.event.get("actor")) for message in captured.control}


def test_each_event_names_the_person_it_grants_and_the_table_it_wrote_by_the_uuid_the_catalog_answers(
    captured: Captured, byo_tenant: Tenant, byo_run: ScenarioRun
) -> None:
    """A notifier picks whom to tell by these fields, the person granted to and the uuid of the table written.

    A uuid stays with its table through a rename, where the name may later belong to another table.
    """
    tenant = byo_tenant
    uuids = uuids_of(tenant.pipeline, (byo_run.raw_table, byo_run.cleaned_table))
    events = [(f"bus {message.stream} #{message.seq}", message.event) for message in captured.lineage]
    events += [(f"feed #{row['seq']}", lineage_event(row)) for row in captured.feed]

    granted = {
        part: sorted((_named(message.event), str((message.event.get("extra") or {}).get("relation"))) for message in _grants_to(captured, person))
        for part, person in tenant.people.items()
    }
    named = {where: _uuids_named(event) for where, event in events}

    assert granted == {
        "admin": [(f"project:{tenant.project}", "admin")],
        "pipeline": sorted([(tenant.raw, "writer"), (tenant.cleaned, "writer")]),
        "consumer": [(tenant.cleaned, "reader")],
    }
    assert named, "the capture holds no lineage event to judge"
    assert named == {where: {table: uuids.get(table) for table in written} for where, written in named.items()}


def test_each_event_is_served_once_and_a_redelivery_is_served_under_its_own_id(captured: Captured, byo_run: ScenarioRun, redelivery: Redelivery) -> None:
    """A follower that remembers ids acts once on an event delivered twice.

    A table's commits are compared in version order, since the feed promises no order of arrival.
    """
    keys = Counter(str(row["event"]["id"]) for row in captured.feed)
    commits = {
        table: sorted(
            ((operation, version) for named, operation, version in map(_commit, captured.feed) if named == table),
            key=lambda commit: (commit[1] is not None, commit[1] or 0),
        )
        for table in (byo_run.raw_table, byo_run.cleaned_table)
    }

    assert [key for key, count in keys.items() if count > 1] == []
    assert commits == {
        byo_run.raw_table: [("declare_table", None), ("create_table", 1), ("insert", 2)],
        byo_run.cleaned_table: [("create_table", 1), ("insert", 2), ("insert", 3)],
    }
    assert redelivery.served == [redelivery.stored_id]


def test_a_forged_copy_with_its_signature_dropped_is_served_by_neither_of_the_catalogs_feeds(forgeries: Forgeries) -> None:
    assert (forgeries.recorded, forgeries.kept) == ([], [])
