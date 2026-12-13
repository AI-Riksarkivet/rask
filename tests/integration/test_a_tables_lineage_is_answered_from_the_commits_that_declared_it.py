"""A table's lineage is answered at the catalog's own doors from the commits that declared it (ADR 0231, [[LH-628]]).

Every commit the catalog announces leaves its provenance as rows of the catalog's database, written with the event the
commit owes: its run, job and author, the table, ref and version it wrote, and each input table at its version. Three
doors answer from them: ``upstream`` and ``downstream`` walk the links a commit confirmed, and ``provenance`` names the run
behind one version. Every table in an answer other than the named one is judged on its own uuid, and one the reader may
not see is left out with the answer saying it is incomplete, and a table reached only through one is marked so. A table is named as its location's claim names it now, so a
rename keeps its chain. A commit whose door stopped before announcing it is recorded when the commit reconcile announces
it; one that failed after declaring confirms no link (`test_an_erasure_finds_every_table_derived_from_a_source.py`).

Driven through the catalog's doors over HTTP on a real Postgres, a real OpenFGA and the catalog's real emitter on a bus
double; the reconcile's case over a live socket, the reconcile judging by the catalog's own rows alone.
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
    """The Context a pipeline's write names its run in: its id derived from ``label``, each input read at ``version``."""
    named = [{"table": name.split("$"), "version": version} for name in inputs]
    run = {"x-rask-run-id": str(uuid.uuid5(uuid.NAMESPACE_URL, label)), "x-rask-job-namespace": "pipelines", "x-rask-job": label}
    return {**_ARROW, **run, **({"x-rask-inputs": json.dumps(named)} if named else {})}


@pytest.fixture
def bus() -> BusDouble:
    """The bus the catalog publishes its announcements on."""
    return BusDouble()


@pytest.fixture
def catalog(governed_catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch) -> Iterator[GovernedCatalog]:
    """The governed catalog announcing every write through its real emitter, which owes each as a row, on ``bus``;
    alice holds namespace ``lance_catalog$db``."""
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
    _create(catalog, _RAW)
    _create(catalog, _REF)
    _create(catalog, _DERIVED, _run("clean", _RAW, _REF))
    uuid_of = {catalog.uuid("table", name, "alice"): name for name in (_RAW, _REF, _DERIVED)}

    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")
    downstream = _get(catalog, f"/management/v1/table/{_RAW}/downstream")
    version = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version=1")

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
    """Whether an ExistOk create committed is what its write did: into a table only declared it writes version 1 under its
    own run and input; onto a table another run wrote it keeps that table, and version 1 stays the first run's."""
    _create(catalog, _RAW)
    _create(catalog, _REF)
    arrange(catalog)

    kept = catalog.client.post(
        f"/v1/table/{_DERIVED}/create", params={"mode": "exist_ok"}, content=_rows(7), headers={**catalog.bearer("alice"), **_run("second", _REF)}
    )
    version = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version=1")
    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")

    # The create's own announcement is the last naming the table: a run's output, or a static change's dataset.
    announced = [event for event in bus.events if _DERIVED in [dataset["name"] for dataset in event.get("outputs", [event.get("dataset", {})])]][-1]
    assert (kept.status_code, kept.json()["version"]) == (200, 1), kept.text
    assert (version["job"], [entry["name"] for entry in version["inputs"]], [table["name"] for table in upstream["tables"]]) == (run, inputs, inputs)
    assert [dataset["name"] for dataset in announced.get("inputs", [])] == ([_REF] if run == "second" else [])


def test_a_table_reached_only_through_one_the_reader_may_not_see_is_marked_and_the_answer_is_incomplete(catalog: GovernedCatalog) -> None:
    """A chain raw, ref, derived, and a table ``both`` written from raw and from ref, read by bob, who may see every table
    but ref: derived is answered marked, with no depth, nothing of ref and no link; ``both`` is reached directly, so it is
    not marked and keeps its own depth. alice, who may see them all, is answered every link and no mark.

    A table the walk reaches within the depth asked only through a hidden table is marked though a longer visible path
    reaches it: a, x, y, c visible and a, h, c through hidden h, asked to depth 2, answer c marked, and to depth 3, at 3.
    No answer carries a depth past the depth asked."""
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
    """A branch created again under its name numbers its versions again: a version is answered from the branch's newest
    incarnation, and one only an earlier incarnation reached is not answered at all."""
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

    # Created again and committed to nothing yet: no version of the dead incarnation is answered, and a branch the table
    # does not list is the spec's branch-not-found.
    recut_with_no_commit = [provenance_of(2, "dev"), provenance_of(1, "nowhere")]
    inserted = catalog.ok(f"/v1/table/{_DERIVED}/insert", "alice", **on_dev, headers=_run("recut", _RAW))

    newest = _get(catalog, f"/management/v1/table/{_DERIVED}/provenance?version={inserted['version']}&branch=dev")
    earlier = provenance_of(3, "dev")
    upstream = _get(catalog, f"/management/v1/table/{_DERIVED}/upstream")
    [via_dev] = [link for link in upstream["links"] if link["input"] == catalog.uuid("table", _REF, "alice")]

    assert recut_with_no_commit == [(404, 11), (404, 22)]
    assert (inserted["version"], newest["job"], [entry["name"] for entry in newest["inputs"]], newest["branch"]) == (2, "recut", [_RAW], "dev")
    assert earlier == (404, 11)
    assert (via_dev["commit"]["ref"], via_dev["commit"]["version"], via_dev["commit"]["job"]) == ("dev", 3, "patch-again")


def test_a_tables_history_names_who_committed_each_version_of_main_and_pages_below_its_bound(catalog: GovernedCatalog) -> None:
    """The commit log joins each version of main to the commit the catalog recorded: its author, and the run its writer
    named, absent where none was named; a version of the same number on a branch never answers for main's. A page ends
    with a token naming its last version, the next page starts below it, and a token the door never gave is refused."""
    on_dev = {"params": {"branch": "dev"}, "content": _rows(3)}
    _create(catalog, _RAW)
    catalog.ok(f"/v1/table/{_RAW}/branches/create", "alice", json={"name": "dev"})
    catalog.ok(f"/v1/table/{_RAW}/insert", "alice", **on_dev, headers=_run("patch"))
    catalog.ok(f"/v1/table/{_RAW}/insert", "alice", content=_rows(4), headers=_ARROW)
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
    assert [(answer.status_code, answer.json()["code"]) for answer in refused] == [(400, 13), (400, 13)]


def test_an_input_renamed_after_its_door_judged_it_is_still_the_input_its_commit_names(
    catalog: GovernedCatalog, bus: BusDouble, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The insert's door judges its run's input, and the input is renamed before the door announces the commit: the
    commit's link and its announcement name the table the door judged, under its name now."""
    from catalog.api import lineage_deps

    _create(catalog, _RAW)
    _create(catalog, _DERIVED)
    raw = catalog.uuid("table", _RAW, "alice")
    announce = lineage_deps.emit_measured_write

    async def renamed_first(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the trailer's own arguments
        await run_in_threadpool(catalog.ok, f"/v1/table/{_RAW}/rename", "alice", json={"new_table_name": "renamed"})
        await announce(*args, **kwargs)

    monkeypatch.setattr(lineage_deps, "emit_measured_write", renamed_first)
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
            # The door's process stops after its commit: neither the event nor its provenance is written.
            async def _stopped(self: OwedPublisher, *args: object) -> Delivery:
                return Delivery(owing=False)

            stopped.setattr(OwedPublisher, "owe", _stopped)
            assert catalog.post(f"/v1/table/{_DERIVED}/create", content=_rows(1, 2), headers=_run("clean", _RAW)).status_code == 200
        before = catalog.get(f"/management/v1/table/{_DERIVED}/upstream").json()
        catalog_tick(catalog_url, commit_reconcile.tick)
        after = catalog.get(f"/management/v1/table/{_DERIVED}/upstream").json()

    assert (before["tables"], _tables(after)) == ([], [(_RAW, True, 1)])
