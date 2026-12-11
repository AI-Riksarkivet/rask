"""What a Phase 1 criterion reads to call the estate correct once a drive has ended (XC-090, XC-091, XC-094, XC-095).

PROVENANCE. Lance holds the ground truth: each ref's version history, and the `rask.*` transaction properties each
commit carries (`read_transaction(v)`; `lance_docs/PROVENANCE.md` § Transaction properties, `catalog.core.run_context`).
The catalog records each commit it announces with the tables it declared it read (`catalog.services.provenance`, ADR
0231), and answers it at its provenance door, `GET /management/v1/table/{id}/provenance`: one edge for each input a run
names, from the version it read to the version and ref it wrote. `history_of` reads the first and `as_named` says what
it must hold, given the commits a writer was told landed; `recorded_edges` reads the second and `edges_named` says what
it must hold, given the first.

WHAT A DRIVE CAUSED. `feed_of` reads every row the catalog's commit feed serves about the scenario's two tables and
`announced` the commit each names; `uuids_of` reads each table's uuid as the catalog's DescribeTable answers it, which is how an event
names the table it is about (`docs/COMMIT-EVENTS.md`).

A branch is its own version history (`lance_docs/lance/format/table/branch_tag.md` § Branch and Tag Specification): its manifests and
transactions live under `tree/<branch>/`, and its history starts after the parent version `_refs/branches/<branch>.json`
records, which the branch lists as the clone it was cut from. So the walk takes the branches Lance lists from `_refs`,
never by listing `tree/`, and reads each one's versions past that parent version.

The provenance door is asked about every version Lance holds, so an edge no version names is found as surely as one
that is missing. A commit is recorded with the event the catalog owes for it, and one whose answer was lost is recorded
by the catalog's reconcile pass, so the read waits out ``within`` while a version names an input the door does not
answer yet. The catalog's control events and write announcements are rows it owes the bus, which no door counts: what it
owes is measured by its relay (`catalog.events_owed.owed`) and paged on by `CatalogEventsOwedAging`.
"""

import json
import os
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Final
from urllib.parse import quote

import byo_scenario as scenario
import lance
import store_identity
from byo_scenario import Commit, Identity, ScenarioRun
from commit_feed import lance_facet, lineage_event, read_forward, written
from pydantic import BaseModel, ConfigDict

from catalog.core.lineage_emit import CREATE_TABLE
from catalog.core.run_context import CREATE_ATTEMPT_PROPERTY
from lakehouse.events.lineage_events import event_identity
from lakehouse.naming import uuid_of
from lakehouse.process.correlation import is_traceparent
from lakehouse.storage.options import StorageOptions


#: The estate's store, which the suites' own store identity reads and writes (`store_options`).
STORE = os.environ.get("LANCE_E2E_S3", "")

#: Each version of a set of tables, as ``(table, branch, version)`` with ``None`` for main, and the `rask.*`
#: properties its commit carries.
type History = dict[tuple[str, str | None, int], dict[str, Any]]


class Edge(BaseModel):
    """One input a commit read, as the catalog's provenance door answers it: the version read, the version and ref
    written, the commit's run and its author."""

    model_config = ConfigDict(frozen=True)

    in_table: str
    in_version: int | None
    in_branch: str | None
    out_table: str
    out_version: int | None
    out_branch: str | None
    writer_run_id: str | None
    author: str | None


class Announcement(BaseModel):
    """One row of the commit feed about a drive's tables: where it sits, the event it announces, and the commit it names."""

    model_config = ConfigDict(frozen=True)

    seq: int
    event_id: str
    event_type: str
    table: str
    operation: str
    #: The version and ref the row names; a definition change names no version, and main is no ref.
    version: int | None
    ref: str | None


#: What a commit's `rask.traceparent` reads as when it is a well-formed W3C traceparent: the trace of the request whose
#: door made the commit (ADR 0209), which no scenario knows before it runs. A malformed one stays as it is, and differs.
DOOR_TRACE: Final = "<the trace of the door's request>"

#: What a commit's `rask.create_attempt` reads as when it is a 32-hex id: the attempt the catalog's create door mints for
#: the version it writes and judges its `table_created` by, fresh per attempt, so no scenario knows it before it runs. A
#: malformed one stays as it is, and differs.
CREATE_ATTEMPT: Final = "<the create door's attempt>"

_ATTEMPT_ID: Final = re.compile(r"[0-9a-f]{32}")


def rask_properties(properties: Mapping[str, str]) -> dict[str, Any]:
    """The `rask.*` entries of a commit's transaction properties, `rask.inputs` decoded, a well-formed
    `rask.traceparent` read as :data:`DOOR_TRACE` and a well-formed `rask.create_attempt` as :data:`CREATE_ATTEMPT`."""
    rask: dict[str, Any] = {key: value for key, value in properties.items() if key.startswith("rask.")}
    if "rask.inputs" in rask:
        rask["rask.inputs"] = json.loads(rask["rask.inputs"])
    if is_traceparent(rask.get("rask.traceparent")):
        rask["rask.traceparent"] = DOOR_TRACE
    if _ATTEMPT_ID.fullmatch(str(rask.get(CREATE_ATTEMPT_PROPERTY, ""))):
        rask[CREATE_ATTEMPT_PROPERTY] = CREATE_ATTEMPT
    return rask


def _door_properties(operation: str | None) -> dict[str, str]:
    """What the catalog door that made a commit stamps beside its run: the operation and the trace of its request, and,
    for a create, the attempt it wrote the version under; a stock client's commit (``None``) carries none of them."""
    if operation is None:
        return {}
    stamped = {"rask.operation": operation, "rask.traceparent": DOOR_TRACE}
    return stamped | {CREATE_ATTEMPT_PROPERTY: CREATE_ATTEMPT} if operation == CREATE_TABLE else stamped


def as_named(commits: Iterable[Commit], *, author: str) -> History:
    """What Lance holds for ``commits`` once ``author`` has committed them: each at its table, ref and version, carrying
    the `rask.*` properties its run names and what the catalog door that made it stamps (:func:`_door_properties`)."""
    return {
        (commit.table, commit.branch, commit.version): rask_properties(commit.run.transaction_properties(author=author)) | _door_properties(commit.operation)
        for commit in commits
    }


def _refs(main: lance.LanceDataset) -> list[tuple[str | None, lance.LanceDataset, int]]:
    """Each ref of a table as ``(branch, its head, the version its own history starts after)``: main from the start, then
    each branch Lance lists under `_refs/branches`, after the parent version it was cut at."""
    branches = main.branches.list()
    return [(None, main, 0), *((name, main.checkout_version((name, None)), int(info["parent_version"])) for name, info in branches.items())]


def history_of(reader: Identity, tables: Iterable[str]) -> History:
    """Every version of every ref of ``tables`` and what its commit carries, read by ``reader``."""
    found: History = {}
    for table in tables:
        main = lance.dataset(namespace_client=reader.namespace(), table_id=table.split("$"))
        for branch, head, parent_version in _refs(main):
            own_versions = [int(listed["version"]) for listed in head.versions() if int(listed["version"]) > parent_version]
            for version in own_versions:
                transaction = head.read_transaction(version)
                assert transaction is not None, f"{table} version {version} on {branch or 'main'} has no transaction to read"
                found[(table, branch, version)] = rask_properties(transaction.transaction_properties or {})
    return found


def edges_named(history: History) -> list[Edge]:
    """The edges Lance's history asserts: one for each input a commit names, from the version read to the version
    written on its ref, on the commit's run and by its author."""
    return [
        Edge(
            in_table="$".join(source["table"]),
            in_version=source.get("version"),
            in_branch=source.get("branch"),
            out_table=table,
            out_version=version,
            out_branch=branch,
            writer_run_id=stamped.get("rask.run_id"),
            author=stamped.get("rask.author"),
        )
        for (table, branch, version), stamped in history.items()
        for source in stamped.get("rask.inputs", [])
    ]


def uuids_of(reader: Identity, tables: Iterable[str]) -> dict[str, str]:
    """Each of ``tables`` mapped to the uuid the catalog's DescribeTable answers ``reader`` for it, its `rask.uuid`
    property (ADR 0173 §11)."""
    from lance_namespace import DescribeTableRequest

    found: dict[str, str] = {}
    for table in tables:
        table_uuid = uuid_of(reader.namespace().describe_table(DescribeTableRequest(id=table.split("$"))).properties)
        assert table_uuid is not None, f"the catalog answers no uuid for {table}"
        found[table] = table_uuid
    return found


def _provenance_of(reader: Identity, table: str, branch: str | None, version: int) -> list[Edge]:
    """The edges the catalog's provenance door answers ``reader`` for ``version`` of ``table`` on ``branch``: one for each
    input its commit declared. A version the catalog recorded no commit of (404) names none."""
    params: dict[str, str | int] = {"version": version} | ({"branch": branch} if branch is not None else {})
    answer = reader.http.get(f"{scenario.CATALOG}/management/v1/table/{quote(table, safe='')}/provenance", params=params, timeout=30)
    if answer.status_code == 404:
        return []
    commit = scenario.ok(answer)
    assert commit["complete"], f"the provenance of {table}@{branch or 'main'}:{version} hides an input from {reader.principal}"
    return [
        Edge(
            in_table=source["name"],
            in_version=source["version"],
            in_branch=source.get("branch"),
            out_table=table,
            out_version=version,
            out_branch=branch,
            writer_run_id=commit.get("run_id"),
            author=commit.get("author"),
        )
        for source in commit["inputs"]
    ]


def recorded_edges(reader: Identity, history: History, *, expected: Iterable[Edge], within: float = scenario.SETTLE_SECONDS) -> list[Edge]:
    """The edges the catalog's provenance door answers ``reader`` for every version in ``history``, read again while
    ``expected`` names an edge they lack and ``within`` lasts, for a commit the catalog's reconcile pass records late."""
    wanted = Counter(expected)
    deadline = time.monotonic() + within
    while True:
        recorded = [edge for table, branch, version in history for edge in _provenance_of(reader, table, branch, version)]
        if wanted <= Counter(recorded) or time.monotonic() > deadline:
            return recorded
        time.sleep(2)


def feed_of(reader: Identity, run: ScenarioRun) -> list[dict[str, Any]]:
    """Every row the commit feed serves about the drive's two tables from where the pipeline began following, oldest
    first. A cleaned write names raw as its input, so a row read through both table filters is one row."""
    rows = {int(row["seq"]): row for table in (run.raw_table, run.cleaned_table) for row in read_forward(reader, since=run.start, table=table)}
    return [rows[seq] for seq in sorted(rows)]


def announced(reader: Identity, run: ScenarioRun) -> list[Announcement]:
    """The drive's feed rows (`feed_of`), each as the event it announces and the commit it names. A definition change
    ends no run, and counts as complete, as the state its envelope's id carries (`@COMPLETE`) says."""
    return [
        Announcement(
            seq=int(row["seq"]),
            event_id=event_identity(event),
            event_type=str(event.get("eventType") or "COMPLETE"),
            table=str(written(event)[0]["name"]),
            operation=str(facet.get("operation")),
            version=facet.get("version"),
            ref=facet.get("ref"),
        )
        for row in feed_of(reader, run)
        for event, facet in ((lineage_event(row), lance_facet(row)),)
    ]


def store_options() -> StorageOptions:
    """A session of the suites' own store identity at the estate's store (`store_identity`): a pipeline that writes a
    dataset before registering it."""
    return store_identity.store_options(STORE)
