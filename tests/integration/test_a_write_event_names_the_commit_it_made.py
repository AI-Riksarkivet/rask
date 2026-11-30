"""A catalog write's lineage event names the commit that write made: its version, its ref, its incarnation.

[[LH-214]]. The WROTE edge is how the graph says which snapshot a run produced, so it must carry the
commit that happened, never a re-read. Three ways the event named some other commit:

* **a reopen for the version.** The ``dir`` backend's ``insert_into_table`` answers ``{}`` on pylance
  12.0.0, so the door reopened the table and stamped whatever was latest — under concurrent appends, the
  other writer's version.
* **a branch write recorded as main.** A branch keeps its own version sequence, so a door that pins the
  branch's number but names no ref (update, delete, the in-pod compact and reindex, schema metadata)
  records a different snapshot.
* **a recreated branch.** It restarts its numbering, so ``(table, ref, N)`` names two commits; pylance's
  ``branch_identifier`` tells the incarnations apart, and the event must carry it.

The event also names the tenant whose watchers it reaches, ``rask_lance.project``: the project of the warehouse the
table's name begins with, however deep the table lies ([[LH-573]]).

Driven through the real catalog app on real pylance, and the event is captured on the WIRE: the real
``BusEmitter`` builds it, owes it as a row of the catalog's database and publishes it, and the bus double stands in for
the bus.
"""

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx2
import lance
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from lance.dataset import Branches
from lance_namespace import connect

from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import OwedPublisher
from catalog.services.tables import versions
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import StorageOptions
from lineage.models import parse_event
from lineage.services.provenance import edges_of
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.callers import person
from tests.control_emitter_double import ControlEmitterDouble
from tests.door_tables import door_table


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$lh214$t"
BRANCH = "dev"
#: The tenants the emitter's resolver answers, keyed by the warehouse a name begins with ([[LH-593]],
#: `catalog.services.warehouses.project_of`), never by a namespace.
TENANTS: Final = frozendict({"lance_catalog": "acme"})


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "v": [f"v{i}" for i in ids]})


@pytest.fixture
def bus(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> BusDouble:
    """The bus the catalog publishes on, which keeps every lineage event as the lineage service would receive it."""
    bus = BusDouble()

    async def _tenant_of(warehouse_id: str) -> str | None:
        return TENANTS.get(warehouse_id)

    state = app_of(real_ns_client).state
    # Each announcement is a row the door publishes once it is owed: a write's right after its commit, a filed marker once
    # its door marks it owed.
    publisher = OwedPublisher(bus, state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
    emitter = make_emitter(
        enabled=True,
        publisher=publisher,
        wiring=LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog", project_resolver=_tenant_of),
    )
    monkeypatch.setattr(state, "lineage_emitter", emitter, raising=False)
    monkeypatch.setattr(state, "owed_publisher", publisher, raising=False)
    return bus


@pytest.fixture
def location(real_ns_client: TestClient) -> str:
    assert real_ns_client.post("/v1/namespace/lance_catalog$lh214/create", json={}).status_code == 200
    created = real_ns_client.post(f"/v1/table/{TABLE}/create?mode=overwrite", content=encode_arrow_stream(_rows(1, 2, 3)), headers=ARROW)
    assert created.status_code == 200, created.text
    return str(real_ns_client.post(f"/v1/table/{TABLE}/describe", json={}).json()["table_uri"])


def _dataset(event: dict[str, Any]) -> dict[str, Any]:
    """The written dataset: a run event's one output, or a DDL change's ``DatasetEvent`` dataset."""
    return dict(event["outputs"][0] if "outputs" in event else event["dataset"])


def _lance(event: dict[str, Any]) -> dict[str, Any]:
    """The ``rask_lance`` facet: on the run, or on the dataset of a ``DatasetEvent``, which has no run."""
    facets = event["run"]["facets"] if "run" in event else event["dataset"]["facets"]
    return dict(facets["rask_lance"])


def _version(event: dict[str, Any]) -> int | None:
    facet = _dataset(event).get("facets", {}).get("version")
    return int(facet["datasetVersion"]) if facet else None


def _ids(location: str, version: int) -> set[int]:
    return set(lance.dataset(location, version=version).to_table(columns=["id"])["id"].to_pylist())


def _head(location: str) -> lance.LanceDataset:
    return lance.dataset(location).checkout_version((BRANCH, None))


def _identifier(location: str) -> str:
    chain = lance.dataset(location).branches.list()[BRANCH]["branch_identifier"]
    return str(chain[-1][1])


def test_concurrent_appends_each_emit_the_version_that_carries_their_own_rows(real_ns_client: TestClient, location: str, bus: BusDouble) -> None:
    """Each append's event names the version whose commit added THAT append's rows, and no other's."""
    markers = list(range(100, 108))
    start = threading.Barrier(len(markers))
    answered: dict[int, int] = {}

    def _append(marker: int) -> None:
        start.wait()
        response = real_ns_client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(marker)), headers=ARROW)
        assert response.status_code == 200, response.text
        answered[marker] = int(response.json()["version"])

    threads = [threading.Thread(target=_append, args=(marker,)) for marker in markers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    inserts = [event for event in bus.events if _lance(event)["operation"] == "insert"]
    emitted = sorted(_version(event) or -1 for event in inserts)
    assert emitted == sorted(answered.values()), f"the events do not name the versions the appends committed: {emitted} vs {answered}"
    for marker, version in answered.items():
        assert _ids(location, version) - _ids(location, version - 1) == {marker}, f"v{version} is not the commit that added row {marker}"


def test_a_schema_change_names_its_own_commit_when_another_writer_commits_before_the_read_back(
    real_ns_client: TestClient, location: str, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-back a schema change's event is built from opens the version the change committed, not the head: another
    writer's commit landing between the two is not attached to this change's WROTE edge."""
    read_back = versions.read_version_and_schema
    landed: list[int] = []

    def _after_another_commit(*args: Any, **kwargs: Any) -> versions.CommitReadback:
        if not landed:
            dataset = lance.dataset(location)
            dataset.delete("id = 1")
            landed.append(lance.dataset(location).version)
        return read_back(*args, **kwargs)

    monkeypatch.setattr(versions, "read_version_and_schema", _after_another_commit)

    response = real_ns_client.post(f"/v1/table/{TABLE}/add_columns", json={"new_columns": [{"name": "x", "expression": "id + 1"}]})

    assert response.status_code == 200, response.text
    committed = int(response.json()["version"])
    [event] = [event for event in bus.events if _lance(event)["operation"] == "add_columns"]
    schema = [field["name"] for field in _dataset(event).get("facets", {}).get("schema", {}).get("fields", [])]
    assert (_version(event), schema, landed) == (committed, ["id", "v", "x"], [committed + 1])


def test_every_branch_door_emits_its_branch_and_that_branchs_version(real_ns_client: TestClient, location: str, bus: BusDouble) -> None:
    """Every door keyed on a ``branch`` request field emits that ref, the branch's head version and schema, and commits
    that version naming its verified caller and the door's own operation ([[LH-497]]).

    Main is moved ahead of the branch first, so a version number read off main is a different number
    rather than a coincidentally equal one.
    """
    from catalog.api.security import CurrentToken

    caller = person(exp=4102444800)
    app_of(real_ns_client).dependency_overrides[CurrentToken.__metadata__[0].dependency] = lambda: caller
    client = real_ns_client
    assert client.post(f"/v1/table/{TABLE}/branches/create", json={"name": BRANCH}).status_code == 200
    for ids in ((4,), (5,), (6,)):
        assert client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(*ids)), headers=ARROW).status_code == 200
    restore_to = _head(location).version
    expected_ref = {"ref": BRANCH, "branchIdentifier": _identifier(location)}

    def _nothing() -> None:
        return None

    doors: list[tuple[str, Callable[[], None], Callable[[], httpx2.Response]]] = [
        ("insert", _nothing, lambda: client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(10)), headers=ARROW)),
        (
            "merge_insert",
            _nothing,
            lambda: client.post(
                f"/v1/table/{TABLE}/merge_insert?branch={BRANCH}&on=id&when_matched_update_all=true&when_not_matched_insert_all=true&use_index=false",
                content=encode_arrow_stream(_rows(10, 11)),
                headers=ARROW,
            ),
        ),
        ("update", _nothing, lambda: client.post(f"/v1/table/{TABLE}/update", json={"branch": BRANCH, "predicate": "id = 10", "updates": [["v", "'up'"]]})),
        ("delete", _nothing, lambda: client.post(f"/v1/table/{TABLE}/delete", json={"branch": BRANCH, "predicate": "id = 11"})),
        (
            "add_columns",
            _nothing,
            lambda: client.post(f"/v1/table/{TABLE}/add_columns", json={"branch": BRANCH, "new_columns": [{"name": "tmp", "expression": "id + 1"}]}),
        ),
        (
            "alter_columns",
            _nothing,
            lambda: client.post(f"/v1/table/{TABLE}/alter_columns", json={"branch": BRANCH, "alterations": [{"path": "tmp", "rename": "kept"}]}),
        ),
        ("drop_columns", _nothing, lambda: client.post(f"/v1/table/{TABLE}/drop_columns", json={"branch": BRANCH, "columns": ["kept"]})),
        (
            "update_field_metadata",
            _nothing,
            lambda: client.post(f"/v1/table/{TABLE}/update_field_metadata", json={"branch": BRANCH, "updates": [{"path": "id", "metadata": {"unit": "n"}}]}),
        ),
        (
            "update_schema_metadata",
            _nothing,
            lambda: client.post(f"/v1/table/{TABLE}/schema_metadata/update", json={"metadata": {"owner": "dev"}, "branch": BRANCH}),
        ),
        ("restore_table", _nothing, lambda: client.post(f"/v1/table/{TABLE}/restore", json={"branch": BRANCH, "version": restore_to})),
    ]

    wrong: list[str] = []
    for operation, prepare, call in doors:
        prepare()
        before = len(bus.events)
        response = call()
        assert response.status_code == 200, f"{operation}: {response.text}"
        emitted = bus.events[before:]
        assert [_lance(event)["operation"] for event in emitted] == [operation], f"{operation}: {[_lance(event) for event in emitted]}"
        event, head = emitted[0], _head(location)
        named = {key: _lance(event).get(key) for key in expected_ref}
        schema = [field["name"] for field in _dataset(event).get("facets", {}).get("schema", {}).get("fields", [])]
        if (named, _version(event), schema) != (expected_ref, head.version, head.schema.names):
            wrong.append(f"{operation}: ref {named} v{_version(event)} {schema}, branch head v{head.version} {head.schema.names}")
        committed = head.read_transaction(head.version)
        stamp = {key: value for key, value in (committed.transaction_properties or {}).items() if key != "rask.traceparent"} if committed is not None else {}
        if stamp != {"rask.author": "dex~alice", "rask.operation": operation}:
            wrong.append(f"{operation}: the branch head v{head.version} committed {stamp}")
    assert not wrong, "branch writes recorded as some other commit:\n" + "\n".join(wrong)


def test_a_recreated_branch_emits_a_different_identifier_for_the_same_version(
    real_ns_client: TestClient, location: str, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``dev@2`` before a delete-and-recreate and ``dev@2`` after it are two commits, and the events say so.

    The ref's own announcements name the same incarnations: the branch created and deleted events, a tag
    pinned on it, and ``list_branches``, so a consumer holding a write event can match it to them.
    """
    client = real_ns_client
    control = ControlEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "control_emitter", control, raising=False)

    def _write_once() -> dict[str, Any]:
        assert client.post(f"/v1/table/{TABLE}/branches/create", json={"name": BRANCH}).status_code == 200
        before = len(bus.events)
        assert client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(9)), headers=ARROW).status_code == 200
        return _lance(bus.events[before]) | {"version": _version(bus.events[before])}

    first = _write_once()
    assert client.post(f"/v1/table/{TABLE}/branches/delete", json={"name": BRANCH}).status_code == 200
    second = _write_once()
    assert client.post(f"/v1/table/{TABLE}/tags/create", json={"tag": "t1", "branch": BRANCH, "version": 2}).status_code == 200
    listed = client.post(f"/v1/table/{TABLE}/branches/list", json={}).json()["branches"][BRANCH]["metadata"]

    assert (first["ref"], first["version"]) == (second["ref"], second["version"]) == (BRANCH, 2), (first, second)
    assert first.get("branchIdentifier") and second.get("branchIdentifier"), (first, second)
    assert first["branchIdentifier"] != second["branchIdentifier"], "two incarnations of dev@2 carry one identifier"
    announced = [(e.action, e.extra.get("branch_identifier")) for e in control.events]
    assert announced == [
        ("table_branch_created", first["branchIdentifier"]),
        ("table_branch_deleted", first["branchIdentifier"]),
        ("table_branch_created", second["branchIdentifier"]),
        ("table_tag_created", second["branchIdentifier"]),
    ], announced
    assert listed.get("branch_identifier") == second["branchIdentifier"], listed


def test_a_branch_lookup_that_walks_past_the_branch_point_finds_nothing_and_raises_nothing(
    real_ns_client: TestClient, location: str, tmp_path: Path, catalog_pool: Database
) -> None:
    """A transaction the branch never committed walks down to the branch's first manifest, which panics on
    ``read_transaction`` (pylance 12.0.0). The lookup runs after a committed restore, so it must answer
    "unknown" rather than raise into a 500 that skips the door's idempotency record."""
    assert real_ns_client.post(f"/v1/table/{TABLE}/branches/create", json={"name": BRANCH}).status_code == 200
    assert real_ns_client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(9)), headers=ARROW).status_code == 200
    ns = connect("dir", {"root": str(tmp_path)})

    from catalog.core.config import get_settings
    from catalog.services import table_claims

    table = door_table(ns, table_claims.claim_store(get_settings()), ["lance_catalog", "lh214", "t"], announces=lambda _operation: True, database=catalog_pool)
    assert versions.committed_version(table, StorageOptions(), "00000000-0000-0000-0000-000000000000", branch=BRANCH) is None


def test_every_event_names_the_table_and_its_namespace_by_their_uuids(real_ns_client: TestClient, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write, a rename, a write and a definition change under the new name, and a drop each announce the table and its
    namespace by their uuids beside their names, on the lineage event and the control event; lineage's projection keeps
    them, and the file's ``lineage.dataset_id`` is the table's uuid ([[LH-522]], ADR 0173 §10).

    The drop's event is built after the table is gone, so it names what the door resolved before it acted.
    """
    from lineage.api.v1.endpoints.events import targeting_view

    client = real_ns_client
    control = ControlEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "control_emitter", control, raising=False)
    assert client.post("/v1/namespace/lance_catalog$lh522/create", json={}).status_code == 200
    assert client.post("/v1/table/lance_catalog$lh522$t/create", content=encode_arrow_stream(_rows(1)), headers=ARROW).status_code == 200
    described = client.post("/v1/table/lance_catalog$lh522$t/describe", json={}).json()
    table_uuid = described["properties"][UUID_PROPERTY]
    namespace_uuid = client.post("/v1/namespace/lance_catalog$lh522/describe", json={}).json()["properties"][UUID_PROPERTY]
    stamped = (lance.dataset(described["location"]).schema.metadata or {}).get(b"lineage.dataset_id")
    for call in (
        lambda: client.post("/v1/table/lance_catalog$lh522$t/insert", content=encode_arrow_stream(_rows(2)), headers=ARROW),
        lambda: client.post("/v1/table/lance_catalog$lh522$t/rename", json={"new_table_name": "u"}),
        lambda: client.post("/v1/table/lance_catalog$lh522$u/insert", content=encode_arrow_stream(_rows(3)), headers=ARROW),
        lambda: client.post("/v1/table/lance_catalog$lh522$u/add_columns", json={"new_columns": [{"name": "w", "expression": "id + 1"}]}),
        lambda: client.post("/v1/table/lance_catalog$lh522$u/drop", json={}),
    ):
        assert call().status_code == 200

    uuids = {"tableUuid": table_uuid, "namespaceUuid": namespace_uuid}

    def _named(dataset: dict[str, Any]) -> dict[str, Any]:
        return {key: dataset.get("facets", {}).get("rask_lance", {}).get(key) for key in uuids}

    announced = [(_lance(event)["operation"], _named(_dataset(event))) for event in bus.events]
    assert announced == [(operation, uuids) for operation in ("create_table", "insert", "rename_table", "insert", "add_columns", "drop_table")], announced
    # One table renamed in place: a DatasetEvent on its new name, naming the old one as the spec's previousIdentifier.
    renamed = bus.events[2]
    lifecycle = {key: value for key, value in renamed["dataset"]["facets"]["lifecycleStateChange"].items() if not key.startswith("_")}
    assert ("run" in renamed, renamed["dataset"]["name"], lifecycle) == (
        False,
        "lance_catalog$lh522$u",
        {"lifecycleStateChange": "RENAME", "previousIdentifier": {"namespace": renamed["dataset"]["namespace"], "name": "lance_catalog$lh522$t"}},
    ), renamed
    projected = [_named(_dataset(targeting_view(event))) for event in bus.events]
    assert projected == [uuids] * len(bus.events), projected
    assert [named for named in [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events] if named[0].startswith("table_")] == [
        ("table_created", table_uuid, namespace_uuid),
        ("table_renamed", table_uuid, namespace_uuid),
        ("table_dropped", table_uuid, namespace_uuid),
    ], [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events]
    # A namespace directly in a warehouse names no namespace above it: the warehouse is governed under its own type.
    assert [named for named in [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events] if named[0] == "namespace_created"] == [
        ("namespace_created", namespace_uuid, None)
    ], [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events]
    assert stamped == table_uuid.encode(), stamped


class _NativePanic(BaseException):
    """Where pylance's panic sits: ``pyo3_runtime.PanicException`` derives from BaseException alone (measured on pylance
    14.0.3), so a stand-in of that shape is how a test raises one by choice."""


def test_an_input_whose_namespace_cannot_be_read_is_announced_without_its_namespace_uuid(
    real_ns_client: TestClient, location: str, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write names its run's input by its uuids after it committed, and the input's namespace is one the request did not
    describe before: a native panic reading it leaves the event without that uuid, and the door answers its commit."""
    from catalog.services import object_uuids

    client = real_ns_client
    assert client.post("/v1/namespace/lance_catalog$feeds/create", json={}).status_code == 200
    created = client.post("/v1/table/lance_catalog$feeds$src/create", content=encode_arrow_stream(_rows(7)), headers=ARROW)
    assert created.status_code == 200, created.text
    source_uuid = client.post("/v1/table/lance_catalog$feeds$src/describe", json={}).json()["properties"][UUID_PROPERTY]
    run = {
        "x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a08",
        "x-rask-job-namespace": "pipelines",
        "x-rask-job": "nightly",
        "x-rask-inputs": json.dumps([{"table": ["lance_catalog", "feeds", "src"], "version": 1}]),
    }
    read = object_uuids.namespace_properties

    def _panics_on_the_inputs_namespace(ns: Any, segments: list[str]) -> dict[str, str] | None:  # noqa: ANN401 — the backend connection, as the real reader takes it
        if segments == ["lance_catalog", "feeds"]:
            raise _NativePanic("called `Result::unwrap()` on an `Err` value")
        return read(ns, segments)

    monkeypatch.setattr(object_uuids, "namespace_properties", _panics_on_the_inputs_namespace)
    as_a_caller_sees_it = TestClient(client.app, raise_server_exceptions=False)
    as_a_caller_sees_it.portal = client.portal
    before = len(bus.events)

    answer = as_a_caller_sees_it.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(9)), headers={**ARROW, **run})

    assert answer.status_code == 200, answer.text
    (written,) = bus.events[before:]
    (source,) = written["inputs"]
    named = {key: source.get("facets", {}).get("rask_lance", {}).get(key) for key in ("tableUuid", "namespaceUuid")}
    assert named == {"tableUuid": source_uuid, "namespaceUuid": None}, source


def test_a_tables_create_names_the_tenant_of_its_warehouse_at_any_depth(real_ns_client: TestClient, bus: BusDouble) -> None:
    """A project's watchers are reached through the event's ``rask_lance.project`` alone, and a tenant is its warehouse's
    project, so a table two namespaces deep is announced under the tenant of the warehouse its name begins with
    ([[LH-573]], [[LH-593]])."""
    for namespace in ("lance_catalog$lh214", "lance_catalog$lh214$raw"):
        assert real_ns_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200

    created = real_ns_client.post("/v1/table/lance_catalog$lh214$raw$t/create", content=encode_arrow_stream(_rows(1)), headers=ARROW)

    assert created.status_code == 200, created.text
    assert [(_lance(event)["operation"], _lance(event).get("project")) for event in bus.events] == [("create_table", "acme")]


def _incarnations(location: str) -> dict[str, str]:
    """Each branch's incarnation as pylance records it: the last uuid of its ``branch_identifier`` chain."""
    return {name: str(entry["branch_identifier"][-1][1]) for name, entry in lance.dataset(location).branches.list().items()}


@pytest.mark.parametrize(
    ("pinned_meanwhile", "status", "removed"),
    [
        pytest.param(False, 200, ["a/b", "a"], id="nested-ones-first"),
        # A tag on `a` landing after the door's check and after `a/b` went: the delete stops at `a`, and `a/b` is gone.
        pytest.param(True, 409, ["a/b"], id="a-pin-since-the-check-stops-it-part-way"),
    ],
)
def test_a_branch_delete_announces_every_branch_it_removes_as_the_incarnation_it_was(
    real_ns_client: TestClient, location: str, monkeypatch: pytest.MonkeyPatch, pinned_meanwhile: bool, status: int, removed: list[str]
) -> None:
    """[[LH-413]] Deleting ``a`` removes ``a/b`` with it ([[LH-203]]), so a console holding the branch list hears both, and
    hears what went even when a pin made since the check stops the delete part-way."""
    client = real_ns_client
    control = ControlEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "control_emitter", control, raising=False)
    # Planted through pylance: the create door refuses a name nesting with another, so only a table made before that
    # refusal carries the pair.
    lance.dataset(location).create_branch("a")
    lance.dataset(location).create_branch("a/b")
    incarnations = _incarnations(location)
    if pinned_meanwhile:
        delete = Branches.delete

        def _delete_then_pin(self: Branches, branch: str) -> None:
            delete(self, branch)
            if branch == "a/b":
                lance.dataset(location).tags.create("pin", ("a", None))

        monkeypatch.setattr(Branches, "delete", _delete_then_pin)

    answer = client.post(f"/v1/table/{TABLE}/branches/delete", json={"name": "a"})

    assert answer.status_code == status, answer.text
    assert [(e.action, e.extra["branch"], e.extra.get("branch_identifier")) for e in control.events] == [
        ("table_branch_deleted", name, incarnations[name]) for name in removed
    ], control.events


def test_an_edge_names_the_incarnation_of_each_branch_it_joins(real_ns_client: TestClient, location: str, bus: BusDouble) -> None:
    """[[LH-413]] An edge reads ``src@feed`` into ``t@dev``; each ref is named with its incarnation, since a branch deleted
    and created again under the name restarts its numbering. The event the catalog emits is the one lineage records."""
    client = real_ns_client
    created = client.post("/v1/table/lance_catalog$lh214$src/create?mode=create", content=encode_arrow_stream(_rows(7)), headers=ARROW)
    assert created.status_code == 200, created.text
    for table, branch in (("lance_catalog$lh214$src", "feed"), (TABLE, BRANCH)):
        assert client.post(f"/v1/table/{table}/branches/create", json={"name": branch}).status_code == 200
    run = {
        "x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07",
        "x-rask-job-namespace": "pipelines",
        "x-rask-job": "nightly",
        "x-rask-inputs": json.dumps([{"table": ["lance_catalog", "lh214", "src"], "version": 1, "branch": "feed"}]),
    }
    before = len(bus.events)

    answer = client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(9)), headers={**ARROW, **run})

    assert answer.status_code == 200, answer.text
    (written,) = bus.events[before:]
    edges = edges_of(parse_event(written), received_at=datetime.now(UTC))
    identifiers = [(edge["in_branch"], edge["in_branch_identifier"], edge["out_branch"], edge["out_branch_identifier"]) for edge in edges]
    source, target = _incarnations(str(created.json()["location"])), _incarnations(location)
    assert identifiers == [("feed", source["feed"], BRANCH, target[BRANCH])], identifiers
    # The writer's run is the commit's parent, on the edge and in the view a notifier reads (ADR 0191).
    from lineage.api.v1.endpoints.events import targeting_view

    named = (edges[0]["writer_run_id"], targeting_view(written)["run"]["facets"]["parent"]["run"])
    assert named == (run["x-rask-run-id"], {"runId": run["x-rask-run-id"]}), named
