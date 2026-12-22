"""A user's own pipeline runs end to end on the live estate, through the catalog's doors with a stock client.

It writes a raw and a cleaned table, follows the commit feed, and marks the version it vetted with a tag of its own
(`byo_scenario.drive`). The session drives it once, and every `phase1` module reads that one run.
"""

import json
import uuid

import byo_scenario as scenario
import lance
import pytest
from botocore.exceptions import ClientError
from byo_scenario import ScenarioRun, Tenant
from commit_feed import lance_facet, lineage_event


pytestmark = [pytest.mark.e2e, pytest.mark.byo_pipeline, pytest.mark.phase1, pytest.mark.skipif(not scenario.LIVE, reason=scenario.REQUIRES)]


def test_a_pipeline_seeds_raw_derives_cleaned_and_readers_of_its_tag_keep_the_version_it_vetted(byo_run: ScenarioRun) -> None:
    run = byo_run
    (insert,) = [lineage_event(row) for row in run.cleaned_rows if lance_facet(row).get("operation") == "insert"]

    assert run.tagged_rows_before_the_move == 8, "a reader of the pipeline's tag saw a version the pipeline had not marked"
    assert run.main_rows_before_the_move == 24
    assert run.tagged_rows_after_the_move == 24
    assert [int(row["seq"]) for row in run.cleaned_rows] == sorted(int(row["seq"]) for row in run.cleaned_rows)
    assert ([dataset["name"] for dataset in insert["inputs"]], insert["run"]["facets"]["parent"]["job"]) == (
        [run.raw_table],
        {"namespace": "byo-pipeline", "name": "byo-cleaned"},
    ), insert
    # The cursor also moves past other tables' commits, which the feed's table filter hides, so it is only held not to go
    # back.
    assert (run.caught_up["events"], run.caught_up["cursor"] >= (run.cursor or 0), run.caught_up["reset"]) == ([], True, False), run.caught_up


def test_the_write_tier_credential_cannot_forge_a_tag(byo_tenant: Tenant) -> None:
    """A table's owner is vended a store credential that writes data files. A tag written straight to the store with it
    would bypass the permission check of the catalog's tag door."""
    table_id = [*byo_tenant.raw.split("$"), "forge"]
    stock = byo_tenant.pipeline.namespace()
    lance.write_dataset(
        scenario.rows_of(range(2)), namespace_client=stock, table_id=table_id, mode="create", data_storage_version="2.2", enable_stable_row_ids=True
    )
    byo_tenant.tables.append("$".join(table_id))
    store, bucket, prefix = scenario.vended_store(byo_tenant.pipeline, table_id)
    listed = store.list_objects_v2(Bucket=bucket, Prefix=f"{prefix}/_versions/")
    # Shows the credential can write, so the refusal below is about `_refs/`.
    store.put_object(Bucket=bucket, Key=f"{prefix}/data/forge-control-{uuid.uuid4().hex}.bin", Body=b"control")

    with pytest.raises(ClientError) as refused:
        store.put_object(Bucket=bucket, Key=f"{prefix}/_refs/tags/{scenario.READY_TAG}.json", Body=json.dumps({"version": 1, "branch": None}).encode())

    assert listed["KeyCount"] >= 1, "the vended credential could not read the table it was vended for"
    assert refused.value.response["Error"]["Code"] == "AccessDenied", refused.value.response
    assert scenario.READY_TAG not in lance.dataset(namespace_client=stock, table_id=table_id).tags.list()
