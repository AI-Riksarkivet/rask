"""A table's compaction and its version clean-up on the deployed release, each told once by whoever did it.

Maintenance lists the compaction that is due and compacts nothing itself: the table's owner does, with a stock client. It
removes old versions itself.
"""

import time
import uuid
from typing import Any, Final

import bus
import byo_scenario as scenario
import lance
import pytest
from bus import BusMessage
from byo_scenario import CATALOG, Identity, Tenant, ok, rows_of
from commit_feed import follow, head, lineage_event, read_forward
from event_contract import CATALOG_SIGNER, MAINTENANCE_SIGNER, commit_of, envelope_errors, facets_of, lineage_errors, stamp_of, tables_of, uuids_named
from lance_namespace import ListTableVersionsRequest
from pydantic import BaseModel
from telemetry import GREPTIME, eventually, spans_of

from lakehouse.naming import UUID_PROPERTY
from tests.traces import trace_id_of


#: The least versions a pass removes (`maintenance.minVersionsToExpire`): with fewer superseded, it removes none.
_LEAST_REMOVED: Final = 20
#: How long a superseded version stays readable for a credential vended before it was replaced (`vending.ttlSeconds`).
_READABLE_SECONDS: Final = 900.0

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not (scenario.LIVE and bus.NATS), reason=f"{scenario.REQUIRES}, and LANCE_E2E_NATS_URL (the bus)"),
]


class _Told(BaseModel):
    """What was told of one operation on a table: the commit feed's rows and the bus's messages, each in stream order."""

    served: list[dict[str, Any]]
    stored: list[BusMessage]


class _SmallWrites(BaseModel):
    """A table of ten rows a commit, and so of one fragment a commit."""

    table_id: list[str]
    uuid: str

    @property
    def name(self) -> str:
        return "$".join(self.table_id)


def _small_writes(tenant: Tenant, *, commits: int) -> _SmallWrites:
    table_id = [*tenant.raw.split("$"), f"maintained-{uuid.uuid4().hex[:6]}"]
    stock = tenant.pipeline.namespace()
    lance.write_dataset(rows_of(range(10)), namespace_client=stock, table_id=table_id, mode="create", data_storage_version="2.2", enable_stable_row_ids=True)
    tenant.tables.append("$".join(table_id))
    for start in range(10, commits * 10, 10):
        lance.write_dataset(rows_of(range(start, start + 10)), namespace_client=stock, table_id=table_id, mode="append")
    described = ok(tenant.pipeline.http.post(f"{CATALOG}/v1/table/{'$'.join(table_id)}/describe", json={}, timeout=60))
    return _SmallWrites(table_id=table_id, uuid=str(described["properties"][UUID_PROPERTY]))


def _open(reader: Identity, table: _SmallWrites) -> lance.LanceDataset:
    return lance.dataset(namespace_client=reader.namespace(), table_id=table.table_id)


def _told(tenant: Tenant, table: _SmallWrites, operation: str, *, since: int | None) -> _Told:
    served = [row for row in read_forward(tenant.pipeline, since=since, table=table.name) if commit_of(row)[1] == operation]
    stored = [
        message
        for message in bus.messages_since("LINEAGE", tenant.created_at)
        if tables_of(message.event) == {table.name} and facets_of(message.event)["rask_lance"]["operation"] == operation
    ]
    return _Told(served=served, stored=stored)


def _contract_errors(told: _Told) -> list[str]:
    return [error for message in told.stored for error in lineage_errors(message.event) + envelope_errors(message)]


def _removal_within(reader: Identity, table: _SmallWrites, seconds: float) -> dict[str, Any] | None:
    """What the table's tasks door says maintenance last removed, or `None` if nothing was within `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        last = ok(reader.http.get(f"{CATALOG}/management/v1/table/{table.name}/tasks", timeout=60)).get("maintenance") or {}
        if (removal := last.get("last_removal")) is not None or time.monotonic() > deadline:
            return removal
        time.sleep(10)


@pytest.mark.compaction
def test_a_compaction_the_owner_makes_is_told_once_per_commit_and_ends_what_was_due(byo_tenant: Tenant) -> None:
    """Four commits leave four small fragments, which Lance's own planner would merge.

    The first commit queues one pass after a delay (`maintenance.queue.commitPassDelaySeconds`), so that pass reads the
    table at the last commit.
    """
    pipeline = byo_tenant.pipeline
    table = _small_writes(byo_tenant, commits=4)

    record = scenario.due_record_at(pipeline, table.uuid, version=4)

    assert record is not None, f"no pass followed the commits on {table.name} within {scenario.COMMIT_PASS_SECONDS:.0f} s: its due record never appeared"
    assert (record["table"], record["version"]) == (table.name, 4), f"no pass followed the last commit on {table.name}: {record}"
    assert record["compaction"] is not None and record["compaction"]["candidate_fragments"] == 4, f"the pass did not list the four commits' fragments: {record}"
    assert record["jobs"] == [{"table": table.name, "operation": "compact", "options": {}}], f"the record's jobs are not one compaction: {record}"

    cursor = head(pipeline)
    compacted = _open(pipeline, table)
    rows = compacted.to_table()
    compacted.optimize.compact_files()

    after = _open(pipeline, table)
    assert after.to_table().sort_by("id") == rows.sort_by("id")
    assert len(after.get_fragments()) == 1
    # Lance commits a compaction twice: it reserves the new fragments' ids, then puts them in the old ones' place.
    commits = [("compact_table", 5), ("compact_table", 6)]
    assert after.version == 6

    follow(pipeline, since=cursor, table=table.name, until=lambda served: (table.name, *commits[-1]) in map(commit_of, served))
    assert scenario.due_record_once_cleared(pipeline, table.uuid) is None, "the compaction is still listed as due"
    told = _told(byo_tenant, table, "compact_table", since=cursor)
    assert sorted(commit_of(row)[1:] for row in told.served) == commits
    assert [message.envelope for message in told.stored] == [row["event"] for row in told.served]
    assert _contract_errors(told) == []
    assert [stamp_of(message.event) for message in told.stored] == [{"author": pipeline.principal, "signer": CATALOG_SIGNER, "for": pipeline.principal}] * 2
    assert [uuids_named(message.event) for message in told.stored] == [{table.name: table.uuid}] * 2

    history = ok(pipeline.http.get(f"{CATALOG}/management/v1/table/{table.name}/history", timeout=60))["versions"]
    named = {(row.get("recorded_operation"), row["version"]): row.get("author") for row in history}
    assert {commit: named.get(commit) for commit in commits} == dict.fromkeys(commits, pipeline.principal)
    recorded = [
        ok(pipeline.http.get(f"{CATALOG}/management/v1/table/{table.name}/provenance", params={"version": version}, timeout=60)) for _, version in commits
    ]
    assert [(commit["operation"], commit["version"], commit["uuid"], commit["author"]) for commit in recorded] == [
        (*commit, table.uuid, pipeline.principal) for commit in commits
    ]


@pytest.mark.cleanup
@pytest.mark.skipif(not GREPTIME, reason="set LANCE_E2E_GREPTIME_URL, where the pass's trace is read")
def test_a_clean_up_is_told_once_by_maintenance_and_leaves_the_latest_version_readable(byo_tenant: Tenant) -> None:
    """The policy is set before the last commits, since a pass sets the time of the next one by the policy it reads.

    The compaction leaves the old versions' data files to them alone, so removing the versions frees those files.
    """
    pipeline = byo_tenant.pipeline
    table = _small_writes(byo_tenant, commits=_LEAST_REMOVED - 1)
    cursor = head(pipeline)
    ok(pipeline.http.post(f"{CATALOG}/management/v1/table/{table.name}/policy/set", json={"retain_versions": 1}, timeout=60))
    _open(pipeline, table).optimize.compact_files()
    latest = _open(pipeline, table)
    rows = latest.to_table()
    assert latest.version == _LEAST_REMOVED + 1

    removal = _removal_within(pipeline, table, _READABLE_SECONDS + scenario.COMMIT_PASS_SECONDS)

    assert removal is not None, f"no pass removed a version of {table.name}"
    assert removal["versions"] == _LEAST_REMOVED and removal["bytes"] > 0, removal
    listed = pipeline.namespace().list_table_versions(ListTableVersionsRequest(id=table.table_id)).versions
    assert [version.version for version in listed] == [latest.version]
    assert _open(pipeline, table).to_table() == rows

    follow(pipeline, since=cursor, table=table.name, until=lambda served: "expire_versions" in {commit_of(row)[1] for row in served})
    told = _told(byo_tenant, table, "expire_versions", since=cursor)
    assert len(told.served) == 1, [lineage_event(row) for row in told.served]
    assert [message.envelope for message in told.stored] == [row["event"] for row in told.served]
    assert _contract_errors(told) == []
    event = told.stored[0].event
    assert stamp_of(event) == {"author": MAINTENANCE_SIGNER, "signer": MAINTENANCE_SIGNER, "for": None}
    assert uuids_named(event) == {table.name: table.uuid}

    carried = told.stored[0].envelope.get("traceparent")
    assert carried is not None, "the clean-up's event names no trace"
    trace_id = trace_id_of(carried)
    of_the_pass = {("maintenance", "process maintenance.task.table"), ("maintenance", "maintenance.expire_versions")}
    eventually(lambda: of_the_pass <= spans_of(trace_id))
