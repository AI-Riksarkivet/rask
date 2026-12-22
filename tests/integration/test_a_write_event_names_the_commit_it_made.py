"""The event of a write names the commit that write made: its version, its branch, and which branch of that name.

The latest version may be another writer's. Each branch counts its versions on its own, and a branch deleted and created
again starts over, so a version number alone can name several commits.
"""

import json
import threading
from collections.abc import Callable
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
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.callers import person
from tests.control_emitter_double import ControlEmitterDouble
from tests.door_tables import door_table


ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
TABLE = "lance_catalog$written$t"
BRANCH = "dev"
#: The project of each warehouse, by the warehouse id a table's name begins with.
TENANTS: Final = frozendict({"lance_catalog": "acme"})


def _rows(*ids: int) -> pa.Table:
    return pa.table({"id": pa.array(ids, pa.int64()), "v": [f"v{i}" for i in ids]})


@pytest.fixture
def bus(real_ns_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> BusDouble:
    """The bus the catalog publishes on. It keeps every event as a follower would receive it."""
    bus = BusDouble()

    async def _tenant_of(warehouse_id: str) -> str | None:
        return TENANTS.get(warehouse_id)

    state = app_of(real_ns_client).state
    # The emitter writes each event as a row in the catalog's database before it publishes it.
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
    assert real_ns_client.post("/v1/namespace/lance_catalog$written/create", json={}).status_code == 200
    created = real_ns_client.post(f"/v1/table/{TABLE}/create?mode=overwrite", content=encode_arrow_stream(_rows(1, 2, 3)), headers=ARROW)
    assert created.status_code == 200, created.text
    return str(real_ns_client.post(f"/v1/table/{TABLE}/describe", json={}).json()["table_uri"])


def _dataset(event: dict[str, Any]) -> dict[str, Any]:
    """The written dataset: the one output of a run event, or the dataset of a `DatasetEvent`."""
    return dict(event["outputs"][0] if "outputs" in event else event["dataset"])


def _lance(event: dict[str, Any]) -> dict[str, Any]:
    """The `rask_lance` facet, from the run, or from the dataset of a `DatasetEvent`, which has no run."""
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
    """The backend does not say which version an insert made, so the door has to find its own commit."""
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
    """The door reads the table again to build its event, and must read the version it committed."""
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
    """Every door that takes a `branch` announces it, and stamps the commit with the caller and its own operation.

    Main is moved ahead first, so that a version read from main by mistake is another number.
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
    """Version 2 of `dev` before it is deleted and created again is another commit than version 2 after.

    The events of the branch and its tags, and the branch list, carry the same identifier, so they can be matched.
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
    """Reading the transaction of a branch's first version panics (pylance 12). The lookup runs after a restore has
    committed, so a panic would answer 500 for a write that landed."""
    assert real_ns_client.post(f"/v1/table/{TABLE}/branches/create", json={"name": BRANCH}).status_code == 200
    assert real_ns_client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(9)), headers=ARROW).status_code == 200
    ns = connect("dir", {"root": str(tmp_path)})

    from catalog.core.config import get_settings
    from catalog.services import table_claims

    table = door_table(ns, table_claims.control_root(get_settings()), ["lance_catalog", "written", "t"], database=catalog_pool)
    assert versions.committed_version(table, StorageOptions(), "00000000-0000-0000-0000-000000000000", branch=BRANCH) is None


def test_every_event_names_the_table_and_its_namespace_by_their_uuids(real_ns_client: TestClient, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> None:
    """The uuids stay the same across a rename. The event of a drop is built after the table is gone, so it names what the
    door found before it acted."""
    client = real_ns_client
    control = ControlEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "control_emitter", control, raising=False)
    assert client.post("/v1/namespace/lance_catalog$renamed/create", json={}).status_code == 200
    assert client.post("/v1/table/lance_catalog$renamed$t/create", content=encode_arrow_stream(_rows(1)), headers=ARROW).status_code == 200
    described = client.post("/v1/table/lance_catalog$renamed$t/describe", json={}).json()
    table_uuid = described["properties"][UUID_PROPERTY]
    namespace_uuid = client.post("/v1/namespace/lance_catalog$renamed/describe", json={}).json()["properties"][UUID_PROPERTY]
    stamped = (lance.dataset(described["location"]).schema.metadata or {}).get(b"lineage.dataset_id")
    for call in (
        lambda: client.post("/v1/table/lance_catalog$renamed$t/insert", content=encode_arrow_stream(_rows(2)), headers=ARROW),
        lambda: client.post("/v1/table/lance_catalog$renamed$t/rename", json={"new_table_name": "u"}),
        lambda: client.post("/v1/table/lance_catalog$renamed$u/insert", content=encode_arrow_stream(_rows(3)), headers=ARROW),
        lambda: client.post("/v1/table/lance_catalog$renamed$u/add_columns", json={"new_columns": [{"name": "w", "expression": "id + 1"}]}),
        lambda: client.post("/v1/table/lance_catalog$renamed$u/drop", json={}),
    ):
        assert call().status_code == 200

    uuids = {"tableUuid": table_uuid, "namespaceUuid": namespace_uuid}

    def _named(dataset: dict[str, Any]) -> dict[str, Any]:
        return {key: dataset.get("facets", {}).get("rask_lance", {}).get(key) for key in uuids}

    announced = [(_lance(event)["operation"], _named(_dataset(event))) for event in bus.events]
    assert announced == [(operation, uuids) for operation in ("create_table", "insert", "rename_table", "insert", "add_columns", "drop_table")], announced
    # A rename is a DatasetEvent on the new name, with the old one as OpenLineage's previousIdentifier.
    renamed = bus.events[2]
    lifecycle = {key: value for key, value in renamed["dataset"]["facets"]["lifecycleStateChange"].items() if not key.startswith("_")}
    assert ("run" in renamed, renamed["dataset"]["name"], lifecycle) == (
        False,
        "lance_catalog$renamed$u",
        {"lifecycleStateChange": "RENAME", "previousIdentifier": {"namespace": renamed["dataset"]["namespace"], "name": "lance_catalog$renamed$t"}},
    ), renamed
    assert [named for named in [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events] if named[0].startswith("table_")] == [
        ("table_created", table_uuid, namespace_uuid),
        ("table_renamed", table_uuid, namespace_uuid),
        ("table_dropped", table_uuid, namespace_uuid),
    ], [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events]
    # A namespace directly in a warehouse has no parent namespace to name.
    assert [named for named in [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events] if named[0] == "namespace_created"] == [
        ("namespace_created", namespace_uuid, None)
    ], [(e.action, e.object_uuid, e.namespace_uuid) for e in control.events]
    assert stamped == table_uuid.encode(), stamped


class _NativePanic(BaseException):
    """Stands in for pylance's `PanicException`, which derives from `BaseException` and not from `Exception`."""


def test_an_input_whose_namespace_cannot_be_read_is_announced_without_its_namespace_uuid(
    real_ns_client: TestClient, location: str, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input's namespace is read after the commit. If that panics, the write has still landed and must say so."""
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
    """The people who watch a project are found through the event's `rask_lance.project` alone."""
    for namespace in ("lance_catalog$written", "lance_catalog$written$raw"):
        assert real_ns_client.post(f"/v1/namespace/{namespace}/create", json={}).status_code == 200

    created = real_ns_client.post("/v1/table/lance_catalog$written$raw$t/create", content=encode_arrow_stream(_rows(1)), headers=ARROW)

    assert created.status_code == 200, created.text
    assert [(_lance(event)["operation"], _lance(event).get("project")) for event in bus.events] == [("create_table", "acme")]


def test_a_write_made_for_a_person_names_them_and_the_next_callers_write_names_nobody(real_ns_client: TestClient, location: str, bus: BusDouble) -> None:
    """A service writes as itself and names the person it writes for in `x-lance-originator`. All requests share one
    emitter, so a name kept on it would end up on another caller's write."""
    bus.sent.clear()
    claimed = {"x-lance-originator": "dex~carol"}

    answers = [
        real_ns_client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(4)), headers=ARROW | claimed),
        real_ns_client.post(f"/v1/table/{TABLE}/insert", content=encode_arrow_stream(_rows(5)), headers=ARROW),
        real_ns_client.post(f"/v1/table/{TABLE}/drop", json={}, headers=claimed),
    ]

    assert [answer.status_code for answer in answers] == [200, 200, 200], [answer.text for answer in answers]
    assert [(_lance(event)["operation"], _lance(event).get("originator")) for event in bus.events] == [
        ("insert", "dex~carol"),
        ("insert", None),
        ("drop_table", "dex~carol"),
    ]


def _incarnations(location: str) -> dict[str, str]:
    """The identifier of each branch: the last uuid of pylance's `branch_identifier` chain."""
    return {name: str(entry["branch_identifier"][-1][1]) for name, entry in lance.dataset(location).branches.list().items()}


@pytest.mark.parametrize(
    ("pinned_meanwhile", "status", "removed"),
    [
        pytest.param(False, 200, ["a/b", "a"], id="nested-ones-first"),
        # A tag is set on `a` after the door checked and after `a/b` was deleted, so the delete stops at `a`.
        pytest.param(True, 409, ["a/b"], id="a-pin-since-the-check-stops-it-part-way"),
    ],
)
def test_a_branch_delete_announces_every_branch_it_removes_as_the_incarnation_it_was(
    real_ns_client: TestClient, location: str, monkeypatch: pytest.MonkeyPatch, pinned_meanwhile: bool, status: int, removed: list[str]
) -> None:
    """Deleting `a` removes `a/b` too. Both are announced, and what went is announced even when a new tag stops the delete
    half-way."""
    client = real_ns_client
    control = ControlEmitterDouble()
    monkeypatch.setattr(app_of(client).state, "control_emitter", control, raising=False)
    # Made with pylance, because the create door refuses a branch name nested under another.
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
    """A run reads branch `feed` of `src` and writes branch `dev` of `t`. The input's identifier is on its dataset, the
    write's on the run."""
    client = real_ns_client
    created = client.post("/v1/table/lance_catalog$written$src/create?mode=create", content=encode_arrow_stream(_rows(7)), headers=ARROW)
    assert created.status_code == 200, created.text
    for table, branch in (("lance_catalog$written$src", "feed"), (TABLE, BRANCH)):
        assert client.post(f"/v1/table/{table}/branches/create", json={"name": branch}).status_code == 200
    run = {
        "x-rask-run-id": "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a07",
        "x-rask-job-namespace": "pipelines",
        "x-rask-job": "nightly",
        "x-rask-inputs": json.dumps([{"table": ["lance_catalog", "written", "src"], "version": 1, "branch": "feed"}]),
    }
    before = len(bus.events)

    answer = client.post(f"/v1/table/{TABLE}/insert?branch={BRANCH}", content=encode_arrow_stream(_rows(9)), headers={**ARROW, **run})

    assert answer.status_code == 200, answer.text
    (written,) = bus.events[before:]
    read, wrote = written["inputs"][0]["facets"]["rask_lance"], written["run"]["facets"]["rask_lance"]
    identifiers = [(read["ref"], read.get("branchIdentifier"), wrote["ref"], wrote.get("branchIdentifier"))]
    source, target = _incarnations(str(created.json()["location"])), _incarnations(location)
    assert identifiers == [("feed", source["feed"], BRANCH, target[BRANCH])], identifiers
    # Each commit is a run of its own, with the writer's run as its parent.
    assert written["run"]["facets"]["parent"]["run"] == {"runId": run["x-rask-run-id"]}, written["run"]["facets"]
