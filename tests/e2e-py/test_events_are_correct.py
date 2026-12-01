"""Criterion 4, events are correct, read off one drive of the shared scenario (XC-094, `byo_scenario`).

Delivery durability is proven elsewhere (the events-owed tests and the chaos drills); that an event arrives says nothing about
whether what arrived is right. This module captures every event the scenario causes, as the bus stored it and as the
catalog's commit feed serves it, and holds them to six claims:

1. each is the shape its contract writes: an OpenLineage event validates against the 2-0-2 schema, its
   `rask_signature` facet against `spec/facets/rask/RaskSignatureRunFacet.json`, and each `rask_lance` and `rask_author`
   facet, in any facet bag, against `RaskLanceFacet.json` and `RaskAuthorFacet.json` and the `_schemaURL` naming it
   ([[LH-500]]); a control event parses strictly as
   the control envelope (`lakehouse.events.control_events.CatalogControlEvent`); and each rides the bus in the CloudEvent its
   contract derives from it (`docs/COMMIT-EVENTS.md` § The envelope on the bus), stored under that envelope's id, the
   message id a stream deduplicates on ([[XC-199]]);
2. the catalog announced each as the person who called its door: the author is that person's principal, the project
   is the tenant, and the catalog signed it on their behalf;
3. each names whom it is about the way a notifier targets it (`docs/COMMIT-EVENTS.md`): a `grant_added` control event
   names the person it grants as `extra.subject`, so each person the drive granted something is named by exactly those
   grants, and a lineage event names each table it wrote by the uuid the catalog's DescribeTable answers for that table
   (`rask_lance.tableUuid`), which no rename moves;
4. each is served once, and a redelivery of the very bytes the bus stored is served again under the event's own
   envelope id, which is how a follower of an at-least-once feed knows it for the event it has already handled
   (`docs/COMMIT-EVENTS.md` § Delivery);
5. a forged copy with its signature dropped, on either lane, is served by neither of the catalog's feeds: its commit
   feed passes the forged run over, and the catalog, which subscribes to its own control lane, keeps the forged control
   event out of the feed it serves (`GET /management/v1/events`, [[CTL-32]]);
6. nothing the scenario caused, nor the redelivery and forgeries above, was parked by lineage's ingest lane or stayed
   staged in the outbox.

WHAT IS NOT CLAIMED, and why. (4) reads the commit feed, which serves every message of the stream the caller may see. Refusing a publish from a client the bus does not admit is the bus's own work (operator mode,
proven by `test_nats_admits_each_client_only_to_its_own_subjects.py`), and both targets run the bus with it off
(XC-159, #650, parked), so (5) rests on the signature alone. The dead-letter counter counts what the lane keeps in the
provenance namespace's `refusals` table, in a telemetry store the kind lane does not run, so (6) reads the table
(`correctness.parked_since`). Whether a person is told is a notifier's claim, and a notifier is a client the lakehouse
does not run (XC-188), so (3) holds the events to what a notifier targets by and reads no notifier.

The module talks to the bus as an outside client (`bus`): it reads by sequence and publishes as a forger would. A
publish on the lineage lane waits until lineage's durable consumer, the one that records it, has acknowledged it, so an
absence asserted afterwards is lineage's decision, never a delivery still in flight. The control lane has no durable
consumer: each catalog replica follows it by reading the stream by sequence, so the forged control event is
judged by the catalog's control feed once that feed holds an event published after the forgery. The redelivery and the
forgeries are module fixtures: each acts once, after the capture that (1) to (3) read, and (6) depends on both, so its
window holds them whichever tests run and in whatever order.

Run with `bash scripts/e2e_live.sh -m phase1 --require-live` against the deployed estate, `make e2e-phase1` with the
addresses set, or the e2e-stack lane, which runs it on every push.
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
from correctness import feed_of, parked_since, settled_outbox_depth, uuids_of
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from lakehouse.events.control_events import CatalogControlEvent, control_signer_role
from lakehouse.events.lineage_events import dataset_uuids, event_identity
from lakehouse.governed.fga_ids import user_object
from lineage.api.ingest_lane import CONSUMER as INGEST_CONSUMER
from lineage.api.ingest_lane import STREAM as INGEST_STREAM
from tests.unit.rask_facets import rask_facet_errors


RELEASE = os.environ.get("LANCE_E2E_RELEASE", "rask")
#: The namespace the release runs in; its ServiceAccounts are the services' signing identities.
RELEASE_NAMESPACE = os.environ.get("LANCE_E2E_RELEASE_NAMESPACE", "default")
#: The catalog's signing identity: its ServiceAccount as the cluster's issuer names it ([[LH-474]]).
CATALOG_SIGNER = f"kubernetes~system:serviceaccount:{RELEASE_NAMESPACE}:{RELEASE}-sa-catalog"

LINEAGE_TOPIC = "lineage.events.v1"
CONTROL_TOPIC = "catalog.control.v1"

_REPO = Path(__file__).resolve().parents[2]
_OPENLINEAGE: dict[str, Any] = json.loads((_REPO / "tests" / "data" / "openlineage-2-0-2.json").read_text())
_SIGNATURE_FACET: dict[str, Any] = json.loads((_REPO / "spec" / "facets" / "rask" / "RaskSignatureRunFacet.json").read_text())
#: The facet schema refers to OpenLineage's `RunFacet` by its published URL, served here from the vendored copy.
_REGISTRY: Registry[Any] = Registry().with_resource(_OPENLINEAGE["$id"], Resource.from_contents(_OPENLINEAGE, default_specification=DRAFT202012))

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.phase1,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


class Captured(BaseModel):
    """What the drive caused, read once it ended: the commit feed's rows over its two tables, oldest first, and the
    tenant's messages on each lane as the bus stored them."""

    feed: list[dict[str, Any]]
    lineage: list[BusMessage]
    control: list[BusMessage]


class Redelivery(BaseModel):
    """What publishing cleaned's insert again changed: the envelope ids of the commit feed's rows for it after that
    publish, and the envelope id the bus first stored it under."""

    served: list[str]
    stored_id: str


class Forgeries(BaseModel):
    """Where the two forgeries went: the commit feed's rows for the forged run, and the catalog's own control feed rows
    for the forged control event."""

    recorded: list[int]
    kept: list[str]


def _kept_by_the_catalog(admin: Identity, *, forged: str, marker: str) -> list[str]:
    """The forged control event's rows in the catalog's control feed, read once the feed holds the creation of
    ``marker``, a namespace the spec's create door made after the forgery was published (`namespace_created`, naming it).

    Each catalog replica follows the control lane by reading its stream by sequence, so the test reads the
    feed rather than a consumer's acknowledgement; the stream reaches it in order, so a feed holding an event published
    after the forgery has judged the forgery too. The marker
    is also the feed's own control: a subscription refusing every event would hold neither.
    """
    deadline = time.monotonic() + scenario.SETTLE_SECONDS
    while True:
        events = scenario.ok(admin.http.get(f"{scenario.CATALOG}/management/v1/events", params={"since": 0}, timeout=30))["events"]
        if any(event.get("action") == "namespace_created" and event.get("object_name") == marker for event in events):
            return [str(event["event_id"]) for event in events if event.get("event_id") == forged]
        assert time.monotonic() < deadline, f"the catalog's control feed never showed {marker}'s creation within {scenario.SETTLE_SECONDS:.0f} s"
        time.sleep(2)


def _facets(event: dict[str, Any]) -> dict[str, Any]:
    """The facet bag the author and the signature ride: the run's on a RunEvent, the dataset's on a DatasetEvent."""
    carrier = event.get("run") if "run" in event else event.get("dataset")
    facets = carrier.get("facets") if isinstance(carrier, dict) else None
    return facets if isinstance(facets, dict) else {}


def _tables_of(event: dict[str, Any]) -> set[str]:
    """The tables an OpenLineage event says it wrote."""
    names = (dataset.get("name") for dataset in written(event))
    return {name for name in names if isinstance(name, str)}


def _uuids_named(event: dict[str, Any]) -> dict[str, str | None]:
    """Each table an OpenLineage event says it wrote, mapped to the `tableUuid` its dataset's `rask_lance` facet carries."""
    return {str(dataset.get("name")): dataset_uuids(dataset).table_uuid for dataset in written(event)}


def _commit(row: dict[str, Any]) -> tuple[str, str, int | None]:
    """``(table, operation, version)`` a feed row announces; a static change names no version."""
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
    """The attributes `docs/COMMIT-EVENTS.md` § The envelope on the bus writes for ``event``, on either lane. Every
    lineage event the lakehouse announces ends its run or is a dataset change; its subject is the one table it writes,
    where the catalog named that table by a uuid."""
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


#: What a publish carries beside the contract's attributes: its trace context, which is telemetry.
_TRACE_ATTRIBUTES = frozenset({"traceparent", "tracestate"})


def _envelope_errors(message: BusMessage) -> list[str]:
    """How ``message`` departs from the envelope its event's contract writes: an attribute the contract writes that
    differs, one it does not write (whatever carried the publish added it), another content type than the structured
    envelope's, and another message id than the envelope's. The trace an envelope carries is telemetry, which
    `test_observability_e2e.py` reads on an estate that runs the chain (ADR 0167)."""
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
    """``message``'s envelope carrying ``event`` under a CloudEvent id of its own, and that id."""
    envelope_id = str(uuid.uuid4())
    return {**message.envelope, "id": envelope_id, "data": event}, envelope_id


def _named(event: dict[str, Any]) -> str:
    """What a control event is about, by name: a table's or namespace's name (`object_name`, its `object_id` names its
    uuid), any other object by its id (`project:<id>`)."""
    return str(event.get("object_name") or event.get("object_id"))


def _of_the_scenario(tenant: Tenant, name: str) -> bool:
    """Whether a control event named ``name`` is about what the scenario made: the tenant's project or warehouse, or its
    raw or cleaned namespace or anything in them. Every name in the tenant's warehouse begins with the project's id,
    and criteria 2 and 5 make objects of their own there, so a name merely carrying the id is not the scenario's."""
    return name in {f"project:{tenant.project}", f"warehouse:{tenant.project}"} or any(
        name == namespace or name.startswith(f"{namespace}$") for namespace in (tenant.raw, tenant.cleaned)
    )


def _grants_to(captured: Captured, person: Identity) -> list[BusMessage]:
    """The `grant_added` messages that name ``person`` as the subject they grant to (`extra.subject`)."""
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
    """Cleaned's insert, published again as the bus stored it: signature and CloudEvent id intact, without the
    `Nats-Msg-Id` the stream would drop it on, so the stream holds it a second time. That is the at-least-once path
    every follower takes when a relay re-publishes or a reconcile announces a commit again. Lineage's lane takes it too,
    so the parks (6) read is held to it."""
    pipeline = byo_tenant.pipeline
    insert = [row for row in captured.feed if _commit(row) == (byo_run.cleaned_table, "insert", 2)]
    assert len(insert) == 1, f"the feed holds {len(insert)} rows for cleaned's insert"
    identity = event_identity(lineage_event(insert[0]))
    stored = [message for message in captured.lineage if event_identity(message.event) == identity]
    assert len(stored) == 1, f"the bus holds {len(stored)} messages for cleaned's insert"

    cursor = head(pipeline)
    seq = bus.publish(LINEAGE_TOPIC, stored[0].envelope, msg_id=None)
    bus.wait_until_acked(INGEST_STREAM, (INGEST_CONSUMER,), seq, within=scenario.SETTLE_SECONDS)
    landed = read_forward(pipeline, since=cursor, table=byo_run.cleaned_table)
    return Redelivery(
        served=[str(row["event"]["id"]) for row in landed if event_identity(lineage_event(row)) == identity], stored_id=str(stored[0].envelope["id"])
    )


@pytest.fixture(scope="module")
def forgeries(captured: Captured, byo_tenant: Tenant, byo_run: ScenarioRun) -> Forgeries:
    """Each lane gets one forgery of a real message: the same bytes under an id of its own, so no dedupe can hide
    it, with the `rask_signature` the catalog put on it removed. The cleaned insert claims the pipeline's authority to
    write cleaned; the pipeline's raw grant names the pipeline as its subject."""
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
    lineage_seq = bus.publish(LINEAGE_TOPIC, lineage_envelope, msg_id=lineage_id)
    bus.publish(CONTROL_TOPIC, control_envelope, msg_id=control_id)
    bus.wait_until_acked(INGEST_STREAM, (INGEST_CONSUMER,), lineage_seq, within=scenario.SETTLE_SECONDS)
    # A namespace the tenant's teardown removes with its warehouse.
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
    """The pipeline made every commit. The catalog signs as itself on behalf of the person it authenticated, so its
    signature names that person."""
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
    """What a notifier targets by, and the lakehouse writes (`docs/COMMIT-EVENTS.md`): a grant
    reaches the person its `extra.subject` names, and a write reaches whoever may read the table its `tableUuid` names,
    so a rename or a name taken again sends it nowhere else. The drive made the admin the project's admin, the pipeline a
    writer on raw and cleaned, and the consumer a reader on cleaned, and granted none of them anything else."""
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
    """Each event once, by its envelope id, and each table's commits each once, compared in version order: arrival order
    is no contract (`docs/COMMIT-EVENTS.md` § Delivery). A redelivery of the bytes the bus stored is served again, under
    the id the bus first stored it under, so a follower keyed on the id acts on the event once."""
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


@pytest.mark.usefixtures("byo_run", "redelivery", "forgeries")
def test_nothing_the_scenario_caused_parked_and_the_outbox_drained(byo_tenant: Tenant) -> None:
    """The window opens at the tenant's creation and holds the drive, the redelivery and the forgeries, which this
    test depends on. The parks and the outbox depth are the estate's: every delivery lineage's lane parked in the window,
    and the set the relay drains, each a committed write not yet confirmed delivered."""
    parked = parked_since(byo_tenant.admin, byo_tenant.created_at)
    depth = settled_outbox_depth(byo_tenant.admin)

    assert (parked, depth) == ([], 0)
