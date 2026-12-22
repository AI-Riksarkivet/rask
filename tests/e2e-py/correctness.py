"""What the estate must hold after a drive, and what it does hold: each table's history, its provenance and its feed.

Lance's own history is the ground truth: a commit's `rask.*` transaction properties name its run and inputs. The
catalog's provenance door must answer the same edges, an edge being one input of one commit.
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


#: The estate's store, which the suites' own store identity reads and writes.
STORE = os.environ.get("LANCE_E2E_S3", "")

#: The `rask.*` properties of each commit, by `(table, branch, version)`, with `None` for main.
type History = dict[tuple[str, str | None, int], dict[str, Any]]


class Edge(BaseModel):
    """One input a commit read: the version read, the version and branch written, and the commit's run and author."""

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
    """One row of the commit feed: its place there, its event, and the commit the event names."""

    model_config = ConfigDict(frozen=True)

    seq: int
    event_id: str
    event_type: str
    table: str
    operation: str
    #: A definition change names no version, and a commit on main names no ref.
    version: int | None
    ref: str | None


#: Stands in for a well-formed `rask.traceparent`, which no scenario can know in advance. A malformed one is kept, so it
#: fails the comparison.
DOOR_TRACE: Final = "<the trace of the door's request>"

#: Stands in for a well-formed `rask.create_attempt`, the id the create door mints per attempt. A malformed one is kept.
CREATE_ATTEMPT: Final = "<the create door's attempt>"

_ATTEMPT_ID: Final = re.compile(r"[0-9a-f]{32}")


def rask_properties(properties: Mapping[str, str]) -> dict[str, Any]:
    """The `rask.*` entries of a commit's transaction properties, with `rask.inputs` decoded and the stand-ins put in."""
    rask: dict[str, Any] = {key: value for key, value in properties.items() if key.startswith("rask.")}
    if "rask.inputs" in rask:
        rask["rask.inputs"] = json.loads(rask["rask.inputs"])
    if is_traceparent(rask.get("rask.traceparent")):
        rask["rask.traceparent"] = DOOR_TRACE
    if _ATTEMPT_ID.fullmatch(str(rask.get(CREATE_ATTEMPT_PROPERTY, ""))):
        rask[CREATE_ATTEMPT_PROPERTY] = CREATE_ATTEMPT
    return rask


def _door_properties(operation: str | None) -> dict[str, str]:
    """What a catalog door stamps on the commit it makes, beside the run. A stock client's commit (`None`) has none of it."""
    if operation is None:
        return {}
    stamped = {"rask.operation": operation, "rask.traceparent": DOOR_TRACE}
    return stamped | {CREATE_ATTEMPT_PROPERTY: CREATE_ATTEMPT} if operation == CREATE_TABLE else stamped


def as_named(commits: Iterable[Commit], *, author: str) -> History:
    """The history Lance must hold once `author` has made `commits`."""
    return {
        (commit.table, commit.branch, commit.version): rask_properties(commit.run.transaction_properties(author=author)) | _door_properties(commit.operation)
        for commit in commits
    }


def _refs(main: lance.LanceDataset) -> list[tuple[str | None, lance.LanceDataset, int]]:
    """Each ref of a table as `(branch, its head, the version its own history starts after)`.

    A branch also lists the parent version it was cut at, which is not a commit of its own.
    """
    branches = main.branches.list()
    return [(None, main, 0), *((name, main.checkout_version((name, None)), int(info["parent_version"])) for name, info in branches.items())]


def history_of(reader: Identity, tables: Iterable[str]) -> History:
    """Every version of every ref of `tables`, and the properties its commit carries, read as `reader`."""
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
    """The edges that Lance's history names: one for each input of each commit."""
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
    """The uuid the catalog's DescribeTable answers `reader` for each of `tables`. An event names its table by it."""
    from lance_namespace import DescribeTableRequest

    found: dict[str, str] = {}
    for table in tables:
        table_uuid = uuid_of(reader.namespace().describe_table(DescribeTableRequest(id=table.split("$"))).properties)
        assert table_uuid is not None, f"the catalog answers no uuid for {table}"
        found[table] = table_uuid
    return found


def _provenance_of(reader: Identity, table: str, branch: str | None, version: int) -> list[Edge]:
    """The edges the catalog's provenance door answers for one version; none when it recorded no commit of it (404)."""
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
    """The edges the catalog's provenance door answers for every version in `history`, whether or not one is expected.

    The door is read again, for up to `within` seconds, while an edge of `expected` is missing: the catalog's reconcile
    pass records a commit whose answer was lost only later.
    """
    wanted = Counter(expected)
    deadline = time.monotonic() + within
    while True:
        recorded = [edge for table, branch, version in history for edge in _provenance_of(reader, table, branch, version)]
        if wanted <= Counter(recorded) or time.monotonic() > deadline:
            return recorded
        time.sleep(2)


def feed_of(reader: Identity, run: ScenarioRun) -> list[dict[str, Any]]:
    """Every row of the commit feed about the drive's two tables, oldest first.

    A write to cleaned names raw as its input, so both table filters answer it; it is one row here.
    """
    rows = {int(row["seq"]): row for table in (run.raw_table, run.cleaned_table) for row in read_forward(reader, since=run.start, table=table)}
    return [rows[seq] for seq in sorted(rows)]


def announced(reader: Identity, run: ScenarioRun) -> list[Announcement]:
    """The drive's feed rows, each as the commit it names. A definition change has no `eventType` and counts as `COMPLETE`."""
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
    """A session of the suites' own store identity, for a pipeline that writes a dataset before registering it."""
    return store_identity.store_options(STORE)
