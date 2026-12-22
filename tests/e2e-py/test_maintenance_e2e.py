"""A maintenance pass follows a table's commits on the deployed release, and lists the compaction that is due.

Maintenance lists the work and compacts nothing itself. The table's owner reads the list at the catalog's door.
"""

import uuid

import byo_scenario as scenario
import lance
import pytest
from byo_scenario import CATALOG, Tenant, ok, rows_of

from lakehouse.naming import UUID_PROPERTY


pytestmark = [pytest.mark.e2e, pytest.mark.compaction, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]


def test_a_commit_is_followed_by_its_tables_pass(byo_tenant: Tenant) -> None:
    """Four commits leave four small fragments, which Lance's own planner would merge.

    The first commit queues one pass after a delay (`maintenance.queue.commitPassDelaySeconds`), so that pass reads the
    table at the last commit.
    """
    table_id = [*byo_tenant.raw.split("$"), f"maintained-{uuid.uuid4().hex[:6]}"]
    table = "$".join(table_id)
    stock = byo_tenant.pipeline.namespace()
    lance.write_dataset(rows_of(range(10)), namespace_client=stock, table_id=table_id, mode="create", data_storage_version="2.2", enable_stable_row_ids=True)
    byo_tenant.tables.append(table)
    for start in (10, 20, 30):
        lance.write_dataset(rows_of(range(start, start + 10)), namespace_client=stock, table_id=table_id, mode="append")
    table_uuid = str(ok(byo_tenant.pipeline.http.post(f"{CATALOG}/v1/table/{table}/describe", json={}, timeout=60))["properties"][UUID_PROPERTY])

    record = scenario.due_record_at(byo_tenant.pipeline, table_uuid, version=4)

    assert record is not None, f"no pass followed the commits on {table} within {scenario.COMMIT_PASS_SECONDS:.0f} s: its due record never appeared"
    assert (record["table"], record["version"]) == (table, 4), f"no pass followed the last commit on {table}: {record}"
    assert record["compaction"] is not None and record["compaction"]["candidate_fragments"] == 4, f"the pass did not list the four commits' fragments: {record}"
    assert record["jobs"] == [{"table": table, "operation": "compact", "options": {}}], f"the record's jobs are not one compaction of {table}: {record}"
