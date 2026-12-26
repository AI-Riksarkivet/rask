"""The catalog answers which tables a table was written from, which were written from it, and which run wrote a version.

It answers from the run and inputs recorded with each commit. A table the reader may not see is left out, and the answer
says that it is incomplete.
"""

import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final

import httpx
import pyarrow as pa
import pytest
from fastapi.concurrency import run_in_threadpool
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientListObjectsRequest
from openfga_sdk.exceptions import ApiException
from openfga_sdk.models.list_objects_response import ListObjectsResponse

from catalog.api.authz import visible_pages
from catalog.services.owed_lineage import LineageWiring, make_emitter
from catalog.services.owed_publisher import Delivery, OwedPublisher
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.governed_catalog import GovernedCatalog
from tests.integration.live_catalog import catalog_bus, catalog_tick, live_catalog


_ARROW: Final = {"Content-Type": ARROW_STREAM_MEDIA_TYPE}
_RAW, _REF, _DERIVED = "lance_catalog$db$raw", "lance_catalog$db$ref", "lance_catalog$db$derived"


def _rows(*ids: int) -> bytes:
    return encode_arrow_stream(pa.table({"id": pa.array(ids, pa.int64())}))


def _run(label: str, *inputs: str, version: int = 1) -> dict[str, str]:
    """The headers that name a write's run, its id derived from `label`, and its `inputs`, each read at `version`."""
    named = [{"table": name.split("$"), "version": version} for name in inputs]
    run = {"x-rask-run-id": str(uuid.uuid5(uuid.NAMESPACE_URL, label)), "x-rask-job-namespace": "pipelines", "x-rask-job": label}
    return {**_ARROW, **run, **({"x-rask-inputs": json.dumps(named)} if named else {})}


@pytest.fixture
def bus() -> BusDouble:
    """The bus the catalog publishes on."""
    return BusDouble()


@pytest.fixture
def catalog(governed_catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> Iterator[GovernedCatalog]:
    """The catalog with authorization on, announcing its writes on `bus`. alice owns namespace `lance_catalog$db`."""
    state = app_of(governed_catalog.client).state
    publisher = OwedPublisher(bus, state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
    wiring = LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog")
    monkeypatch.setattr(state, "lineage_emitter", make_emitter(enabled=True, publisher=publisher, wiring=wiring), raising=False)
    monkeypatch.setattr(state, "owed_publisher", publisher, raising=False)
    assert governed_catalog.create_in_the_estate("alice", "db").status_code == 200
    yield governed_catalog


def _get(catalog: GovernedCatalog, path: str, user_id: str = "alice") -> dict[str, Any]:
    answer = catalog.client.get(path, headers=catalog.bearer(user_id))
    assert answer.status_code == 200, f"{path}: {answer.status_code} {answer.text}"
    return dict(answer.json())


def _create(catalog: GovernedCatalog, table: str, headers: dict[str, str] | None = None) -> None:
    catalog.ok(f"/v1/table/{table}/create", "alice", content=_rows(1, 2), headers=headers or _ARROW)


def _tables(answer: dict[str, Any]) -> list[tuple[str, bool, int]]:
    return [(table["name"], table["standing"], table["depth"]) for table in answer["tables"]]


def _links(answer: dict[str, Any], names: dict[str, str]) -> set[tuple[str, str]]:
    return {(names[link["output"]], names[link["input"]]) for link in answer["links"]}


def test_a_table_written_from_two_inputs_is_answered_at_all_three_doors(catalog: GovernedCatalog) -> None:
    """A change of schema metadata is a later commit that writes nothing, so the table's last write stays the one before it."""
    _create(catalog, _RAW)
    _create(catalog, _REF)
    _create(catalog, _DERIVED, _run("clean", _RAW, _REF))
    uuid_of = {catalog.uuid("table", name, "alice"): name for name in (_RAW, _REF, _DERIVED)}

    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")
    downstream = _get(catalog, f"/management/v1/table/{_RAW}/downstream")
    version = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version=1")
    catalog.ok(f"/v1/table/{_DERIVED}/schema_metadata/update", "alice", json={"owner": "alice"})
    last_write = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance")

    assert (sorted(_tables(upstream)), _links(upstream, uuid_of), upstream["complete"]) == (
        [(_RAW, True, 1), (_REF, True, 1)],
        {(_DERIVED, _RAW), (_DERIVED, _REF)},
        True,
    )
    [commit] = {json.dumps(link["commit"], sort_keys=True) for link in upstream["links"] if uuid_of[link["input"]] == _RAW}
    assert {key: json.loads(commit)[key] for key in ("operation", "author", "version", "input_version", "job_namespace", "job", "run_id")} == {
        "operation": "create_table",
        "author": "dex~alice",
        "version": 1,
        "input_version": 1,
        "job_namespace": "pipelines",
        "job": "clean",
        "run_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "clean")),
    }
    assert (_tables(downstream), downstream["complete"]) == ([(_DERIVED, True, 1)], True)
    assert (
        version["operation"],
        version["author"],
        version["run_id"],
        version["job"],
        sorted((entry["name"], entry["version"]) for entry in version["inputs"]),
    ) == (
        "create_table",
        "dex~alice",
        str(uuid.uuid5(uuid.NAMESPACE_URL, "clean")),
        "clean",
        [(_RAW, 1), (_REF, 1)],
    )
    assert last_write == version


def _declare_the_derived_table(catalog: GovernedCatalog) -> None:
    catalog.ok(f"/v1/table/{_DERIVED}/declare", "alice", json={})


def _write_the_derived_table_from_raw(catalog: GovernedCatalog) -> None:
    _create(catalog, _DERIVED, _run("first", _RAW))


@pytest.mark.parametrize(
    ("arrange", "run", "inputs"),
    [
        pytest.param(_declare_the_derived_table, "second", [_REF], id="into-a-table-only-declared-it-commits-version-1"),
        pytest.param(_write_the_derived_table_from_raw, "first", [_RAW], id="onto-a-standing-table-it-commits-nothing"),
    ],
)
def test_an_exist_ok_create_records_the_commit_its_write_made_and_no_other(
    catalog: GovernedCatalog, bus: BusDouble, arrange: Callable[[GovernedCatalog], None], run: str, inputs: list[str]
) -> None:
    """An ExistOk create writes version 1 of a table that was only declared. On a written table it commits nothing, and
    version 1 stays the first run's."""
    _create(catalog, _RAW)
    _create(catalog, _REF)
    arrange(catalog)

    kept = catalog.client.post(
        f"/v1/table/{_DERIVED}/create", params={"mode": "exist_ok"}, content=_rows(7), headers={**catalog.bearer("alice"), **_run("second", _REF)}
    )
    version = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version=1")
    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")

    # The create's announcement is the last one naming the table, as a run's output or as an event's dataset.
    announced = [event for event in bus.events if _DERIVED in [dataset["name"] for dataset in event.get("outputs", [event.get("dataset", {})])]][-1]
    assert (kept.status_code, kept.json()["version"]) == (200, 1), kept.text
    assert (version["job"], [entry["name"] for entry in version["inputs"]], [table["name"] for table in upstream["tables"]]) == (run, inputs, inputs)
    assert [dataset["name"] for dataset in announced.get("inputs", [])] == ([_REF] if run == "second" else [])


def test_a_table_reached_only_through_one_the_reader_may_not_see_is_marked_and_the_answer_is_incomplete(catalog: GovernedCatalog) -> None:
    """`derived` is written from `ref`, which is written from `raw`, and `both` from `raw` and `ref`. bob may not see `ref`,
    so he is told of `derived` only that it is reached through a hidden table. `both` he also reaches directly.

    Then `c` is two steps from `a` through the hidden `h` and three through visible tables. Asked to depth 2 it is marked,
    and asked to depth 3 it is answered at 3.
    """
    both = "lance_catalog$db$both"
    _create(catalog, _RAW)
    _create(catalog, _REF, _run("first", _RAW))
    _create(catalog, _DERIVED, _run("second", _REF))
    _create(catalog, both, _run("third", _RAW, _REF))
    for table in (_DERIVED, _RAW, both):
        catalog.ok(f"/management/v1/table/{table}/access/grant", "alice", json={"user": "dex~bob", "relation": "reader"})

    seen_by_bob = _get(catalog, f"/management/v1/table/{_RAW}/downstream", "bob")
    seen_by_alice = _get(catalog, f"/management/v1/table/{_RAW}/downstream", "alice")

    marked = sorted((table["name"], table["depth"], table["via_hidden"]) for table in seen_by_bob["tables"])
    links = [(link["output"], link["input"]) for link in seen_by_bob["links"]]
    uuid_of = {name: catalog.uuid("table", name, "alice") for name in (_RAW, both)}
    assert (marked, links, seen_by_bob["complete"]) == ([(both, 1, False), (_DERIVED, None, True)], [(uuid_of[both], uuid_of[_RAW])], False)
    assert ([table["via_hidden"] for table in seen_by_alice["tables"]], len(seen_by_alice["links"]), seen_by_alice["complete"]) == ([False] * 3, 4, True)

    a, x, y, h, c = (f"lance_catalog$db${name}" for name in ("a", "x", "y", "h", "c"))
    _create(catalog, a)
    _create(catalog, x, _run("ax", a))
    _create(catalog, y, _run("xy", x))
    _create(catalog, h, _run("ah", a))
    _create(catalog, c, _run("yhc", y, h))
    for table in (a, x, y, c):
        catalog.ok(f"/management/v1/table/{table}/access/grant", "alice", json={"user": "dex~bob", "relation": "reader"})
    bounded = {depth: _get(catalog, f"/management/v1/table/{a}/downstream?depth={depth}", "bob") for depth in (2, 3)}

    answered = {depth: {table["name"]: (table["depth"], table["via_hidden"]) for table in answer["tables"]} for depth, answer in bounded.items()}
    assert (answered[2][c], answered[3][c]) == ((None, True), (3, False))
    assert all(table["depth"] is None or table["depth"] <= depth for depth, answer in bounded.items() for table in answer["tables"])


def test_a_renamed_input_keeps_its_chain_under_its_new_name(catalog: GovernedCatalog) -> None:
    _create(catalog, _RAW)
    _create(catalog, _DERIVED, _run("clean", _RAW))
    catalog.ok(f"/v1/table/{_RAW}/rename", "alice", json={"new_table_name": "renamed"})

    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")
    downstream = _get(catalog, "/management/v1/table/lance_catalog$db$renamed/downstream")

    assert (_tables(upstream), _tables(downstream)) == ([("lance_catalog$db$renamed", True, 1)], [(_DERIVED, True, 1)])


def test_a_walk_stops_at_the_depth_asked_and_says_more_lies_beyond(catalog: GovernedCatalog) -> None:
    chain = [f"lance_catalog$db$t{step}" for step in range(4)]
    _create(catalog, chain[0])
    for step in range(1, 4):
        _create(catalog, chain[step], _run(f"step-{step}", chain[step - 1]))

    two = _get(catalog, f"/management/v1/table/{chain[3]}/upstream?depth=2")
    three = _get(catalog, f"/management/v1/table/{chain[3]}/upstream?depth=3")
    out_of_range = [
        catalog.client.get(f"/management/v1/table/{chain[3]}/upstream?depth={depth}", headers=catalog.bearer("alice")).status_code for depth in (0, 21)
    ]

    assert (_tables(two), two["complete"]) == ([(chain[2], True, 1), (chain[1], True, 2)], False)
    assert (_tables(three), three["complete"]) == ([(chain[2], True, 1), (chain[1], True, 2), (chain[0], True, 3)], True)
    assert out_of_range == [400, 400]


def test_a_commit_on_a_branch_is_answered_on_that_branch_in_its_newest_incarnation(catalog: GovernedCatalog) -> None:
    """A branch deleted and created again under its name starts its version numbers over. Versions of the deleted branch
    are never answered, nor is a branch's write as main's last one."""
    _create(catalog, _RAW)
    _create(catalog, _REF)
    _create(catalog, _DERIVED, _run("clean", _RAW))
    on_dev = {"params": {"branch": "dev"}, "content": _rows(3)}
    catalog.ok(f"/v1/table/{_DERIVED}/branches/create", "alice", json={"name": "dev"})
    for label in ("patch", "patch-again"):
        catalog.ok(f"/v1/table/{_DERIVED}/insert", "alice", **on_dev, headers=_run(label, _REF))
    catalog.ok(f"/v1/table/{_DERIVED}/branches/delete", "alice", json={"name": "dev"})
    catalog.ok(f"/v1/table/{_DERIVED}/branches/create", "alice", json={"name": "dev"})

    def provenance_of(version: int, branch: str) -> tuple[int, int | None]:
        answer = catalog.client.get(f"/management/v1/table/{_DERIVED}/provenance?version={version}&branch={branch}", headers=catalog.bearer("alice"))
        return answer.status_code, answer.json().get("code")

    # Created again with no commit yet, the branch has no version to answer.
    recut_with_no_commit = [provenance_of(2, "dev"), provenance_of(1, "nowhere")]
    unwritten = catalog.client.get(f"/management/v1/table/{_DERIVED}/provenance?branch=dev", headers=catalog.bearer("alice"))
    inserted = catalog.ok(f"/v1/table/{_DERIVED}/insert", "alice", **on_dev, headers=_run("recut", _RAW))

    newest = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version={inserted['version']}&branch=dev")
    earlier = provenance_of(3, "dev")
    last_on_dev = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?branch=dev")
    last_on_main = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance")
    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")
    [via_dev] = [link for link in upstream["links"] if link["input"] == catalog.uuid("table", _REF, "alice")]

    assert recut_with_no_commit == [(404, 11), (404, 22)]
    assert (inserted["version"], newest["job"], [entry["name"] for entry in newest["inputs"]], newest["branch"]) == (2, "recut", [_RAW], "dev")
    assert earlier == (404, 11)
    refusal = unwritten.json()
    assert (unwritten.status_code, refusal.get("code"), refusal.get("detail")) == (404, 11, f"no write of branch dev of {_DERIVED} is recorded")
    assert last_on_dev == newest
    assert (last_on_main["version"], last_on_main["job"], last_on_main.get("branch")) == (1, "clean", None)
    assert (via_dev["commit"]["ref"], via_dev["commit"]["version"], via_dev["commit"]["job"]) == ("dev", 3, "patch-again")


def test_a_tables_history_names_who_committed_each_version_of_main_and_pages_below_its_bound(catalog: GovernedCatalog) -> None:
    """A branch has a version of the same number, whose author and operation must not be named for main's.

    Lance calls a merge that only inserts an `Update`, so a version keeps the catalog's name for its operation beside Lance's.
    """
    on_dev = {"params": {"branch": "dev"}, "content": _rows(3)}
    merge = {"on": "id", "when_not_matched_insert_all": "true"}
    _create(catalog, _RAW)
    catalog.ok(f"/v1/table/{_RAW}/branches/create", "alice", json={"name": "dev"})
    catalog.ok(f"/v1/table/{_RAW}/insert", "alice", **on_dev, headers=_run("patch"))
    catalog.ok(f"/v1/table/{_RAW}/merge_insert", "alice", params=merge, content=_rows(4), headers=_ARROW)
    catalog.ok(f"/v1/table/{_RAW}/insert", "alice", content=_rows(5), headers=_run("clean"))

    first = _get(catalog, f"/management/v1/table/{_RAW}/history?limit=2")
    rest = _get(catalog, f"/management/v1/table/{_RAW}/history?limit=2&page_token={first['page_token']}")
    refused = [
        catalog.client.get(f"/management/v1/table/{_RAW}/history", params={"page_token": token}, headers=catalog.bearer("alice"))
        for token in ("v2", "9" * 5000)
    ]

    def who(page: dict[str, Any]) -> list[tuple[int, str | None, str | None, str | None]]:
        return [(row["version"], row.get("author"), row.get("job"), row.get("run_id")) for row in page["versions"]]

    assert (who(first), first["page_token"], who(rest), "page_token" in rest) == (
        [(3, "dex~alice", "clean", str(uuid.uuid5(uuid.NAMESPACE_URL, "clean"))), (2, "dex~alice", None, None)],
        "2",
        [(1, "dex~alice", None, None)],
        False,
    )
    assert [(row["version"], row["operation"], row.get("recorded_operation")) for row in first["versions"] + rest["versions"]] == [
        (3, "Append", "insert"),
        (2, "Update", "merge_insert"),
        (1, "Overwrite", "create_table"),
    ]
    assert [(answer.status_code, answer.json()["code"]) for answer in refused] == [(400, 13), (400, 13)]


_list_objects = OpenFgaClient.list_objects


async def _lists_no_tables(client: OpenFgaClient, body: ClientListObjectsRequest, options: dict[str, Any] | None = None) -> ListObjectsResponse:
    """OpenFGA's list of anything but the caller's tables, which it does not answer."""
    if body.type == "table":
        raise ApiException(status=503, reason="Service Unavailable")
    return await _list_objects(client, body, options)


def _pages_of_one(catalog: GovernedCatalog, door: str, person: str) -> list[dict[str, Any]]:
    """Every page of `door`, read one item at a time."""
    pages: list[dict[str, Any]] = []
    token = ""
    while token is not None:
        pages.append(_get(catalog, f"{door}?limit=1&page_token={token}", person))
        token = pages[-1]["page_token"]
    return pages


@pytest.mark.parametrize("narrowed", [pytest.param(True, id="read-from-the-callers-tables"), pytest.param(False, id="judged-one-by-one")])
def test_a_projects_commits_are_its_own_newest_first_without_those_of_a_hidden_table(
    catalog: GovernedCatalog, monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    """Project `quiet` commits first and `busy` after it. bob, a member of `quiet`, may see `shown` and the dropped `gone`.

    `hidden` holds the newest commit and one between those he may see. Where OpenFGA does not list his tables, and a request
    judges a single commit, a page that met only `hidden` is empty and its token leads on.
    """
    for project in ("quiet", "busy"):
        catalog.serve_warehouse({"id": f"{project}-wh", "project": project})
        catalog.store.write((f"project:{project}", "project", f"warehouse:{project}-wh"), (catalog.person("alice"), "admin", f"project:{project}"))
        catalog.store.write((catalog.person("alice"), "writer", f"warehouse:{project}-wh"))
        catalog.ok(f"/v1/namespace/{project}-wh$ns/create", "alice", json={})
    shown, hidden, gone, noisy = "quiet-wh$ns$shown", "quiet-wh$ns$hidden", "quiet-wh$ns$gone", "busy-wh$ns$noisy"
    _create(catalog, gone)
    _create(catalog, shown, _run("load"))
    _create(catalog, hidden)
    catalog.ok(f"/v1/table/{shown}/branches/create", "alice", json={"name": "dev"})
    on_dev = catalog.ok(f"/v1/table/{shown}/insert", "alice", params={"branch": "dev"}, content=_rows(3), headers=_ARROW)["version"]
    catalog.ok(f"/v1/table/{hidden}/insert", "alice", content=_rows(3), headers=_ARROW)
    uuids = {name: catalog.uuid("table", name, "alice") for name in (shown, hidden, gone)}
    catalog.store.write(
        (catalog.person("bob"), "member", "project:quiet"),
        ("warehouse:quiet-wh", "child", "project:quiet"),
        *((catalog.person(reader), "reader", f"table:{uuids[name]}") for reader in ("bob", "dave") for name in (shown, gone)),
    )
    catalog.ok(f"/v1/table/{gone}/drop", "alice", json={})
    _create(catalog, noisy)
    for row in range(3):
        catalog.ok(f"/v1/table/{noisy}/insert", "alice", content=_rows(row), headers=_ARROW)
    if not narrowed:
        monkeypatch.setattr(OpenFgaClient, "list_objects", _lists_no_tables)
    door = "/management/v1/projects/quiet/commits"

    whole = _get(catalog, door)
    of_quiet = _get(catalog, f"{door}?limit=1")["page_token"]
    elsewhere = catalog.client.get(f"/management/v1/projects/busy/commits?page_token={of_quiet}", headers=catalog.bearer("alice"))
    monkeypatch.setattr(visible_pages, "MOST_JUDGED", 1)
    pages = _pages_of_one(catalog, door, "bob")
    refused = [catalog.client.get(f"/management/v1/projects/quiet{tail}", headers=catalog.bearer("mallory")) for tail in ("", "/commits")]
    # Its row in the catalog goes with the deregister, and its provenance rows stay.
    catalog.ok(f"/v1/table/{hidden}/deregister", "alice", json={})
    without = _pages_of_one(catalog, door, "bob")
    # dave may read the same two tables, and is no member of the project.
    in_part = _pages_of_one(catalog, door, "dave")
    # `quiet` takes the id of the warehouse `busy` purged, so the names of `busy`'s former tables start with it.
    purged = catalog.client.delete("/management/v1/warehouses/busy-wh?cascade=true&purge_bucket=true", headers=catalog.bearer("alice"))
    assert purged.status_code == 200, purged.text
    catalog.serve_warehouse({"id": "busy-wh", "project": "quiet"})
    after_reuse = _pages_of_one(catalog, door, "bob")
    # The release revokes every grant on `gone`, and its row stays until its bytes are purged.
    catalog.store.write((catalog.person("alice"), "reclaimer", "estate:rask"))
    released = catalog.ok(f"/management/v1/trash/table/{uuids[gone]}/release", "alice")
    after_release = _pages_of_one(catalog, door, "bob")

    everything = [(hidden, 2, None), (shown, on_dev, "dev"), (hidden, 1, None), (shown, 1, None), (gone, 1, None)]
    assert ([(row["table"], row["version"], row["branch"]) for row in whole["commits"]], whole["complete"], whole["page_token"]) == (everything, True, None)
    served = [row for page in pages for row in page["commits"]]
    assert [(row["table"], row["version"], row["branch"]) for row in served] == [commit for commit in everything if commit[0] != hidden]
    assert [(row["uuid"], row["standing"]) for row in served] == [(uuids[shown], True), (uuids[shown], True), (uuids[gone], False)]
    assert {key: served[1][key] for key in ("operation", "author", "run_id", "job_namespace", "job")} == {
        "operation": "create_table",
        "author": "dex~alice",
        "run_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "load")),
        "job_namespace": "pipelines",
        "job": "load",
    }
    # A page is incomplete exactly where a commit of `hidden` lies among those it covers.
    assert [(len(page["commits"]), page["complete"]) for page in pages] == (
        [(1, False), (1, False), (1, True)] if narrowed else [(0, False), (1, True), (0, False), (1, True), (1, True)]
    )
    assert hidden not in json.dumps(pages) and uuids[hidden] not in json.dumps(pages)
    for listed in (after_reuse, without):
        assert ([row for page in listed for row in page["commits"]], [page["complete"] for page in listed]) == (served, [True] * 3)
    # Nothing was left out for dave either, but a complete page would tell when another table is written.
    assert ([row for page in in_part for row in page["commits"]], [page["complete"] for page in in_part]) == (served, [False] * 3)
    assert released["stamped"] is True
    assert ([row for page in after_release for row in page["commits"]], [page["complete"] for page in after_release]) == (served[:2], [True] * 2)
    # Read under another project, a token would tell when the commit it stopped at was made.
    assert (elsewhere.status_code, elsewhere.json().get("code")) == (400, 13), elsewhere.text
    assert [(answer.status_code, answer.json()["code"], answer.json()["detail"]) for answer in refused] == [(404, 1, "project not found: quiet")] * 2


def test_an_input_renamed_after_its_door_judged_it_is_still_the_input_its_commit_names(
    catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input is renamed while the insert runs. The insert is still recorded as reading that table, under its new name."""
    from catalog.api import lineage_deps

    _create(catalog, _RAW)
    _create(catalog, _DERIVED)
    raw = catalog.uuid("table", _RAW, "alice")
    announce = lineage_deps.emit_committed_write

    async def renamed_first(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the trailer's own arguments
        await run_in_threadpool(catalog.ok, f"/v1/table/{_RAW}/rename", "alice", json={"new_table_name": "renamed"})
        await announce(*args, **kwargs)

    monkeypatch.setattr(lineage_deps, "emit_committed_write", renamed_first)
    inserted = catalog.ok(f"/v1/table/{_DERIVED}/insert", "alice", content=_rows(3), headers=_run("append", _RAW))

    version = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version={inserted['version']}")
    [announced] = [event for event in bus.events if "run" in event and event["run"]["facets"]["rask_lance"]["operation"] == "insert"]

    assert [(entry["uuid"], entry["name"]) for entry in version["inputs"]] == [(raw, "lance_catalog$db$renamed")]
    assert [dataset["facets"]["rask_lance"]["tableUuid"] for dataset in announced["inputs"]] == [raw]


def test_a_commit_whose_door_stopped_before_announcing_it_is_recorded_by_the_reconcile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from catalog.api import commit_reconcile

    catalog_bus(monkeypatch)
    env = {"LANCE_COMMIT_RECONCILE_GRACE_SECONDS": "0", "LANCE_COMMIT_RECONCILE_PERIOD_SECONDS": "86400"}
    with live_catalog(tmp_path / "catalog", monkeypatch, **env) as catalog_url, httpx.Client(base_url=catalog_url, timeout=60) as catalog:
        assert catalog.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        assert catalog.post(f"/v1/table/{_RAW}/create", content=_rows(1, 2), headers=_ARROW).status_code == 200
        with monkeypatch.context() as stopped:
            # The door stops after its commit, before it writes the event or the provenance.
            async def _stopped(self: OwedPublisher, *args: object) -> Delivery:
                return Delivery(owing=False)

            stopped.setattr(OwedPublisher, "owe", _stopped)
            assert catalog.post(f"/v1/table/{_DERIVED}/create", content=_rows(1, 2), headers=_run("clean", _RAW)).status_code == 200
        before = catalog.get(f"/management/v1/table/{_DERIVED}/upstream").json()
        catalog_tick(catalog_url, commit_reconcile.tick)
        after = catalog.get(f"/management/v1/table/{_DERIVED}/upstream").json()

    assert (before["tables"], _tables(after)) == ([], [(_RAW, True, 1)])
