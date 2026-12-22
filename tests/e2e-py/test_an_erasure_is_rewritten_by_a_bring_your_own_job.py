"""An owner asks for a person's data to be erased, a job of the user's own rewrites the table, and the catalog verifies it.

The catalog records the request as an obligation and changes no data itself. It releases the obligation only once its own
reading of storage finds nothing left.
"""

import uuid
from collections.abc import Iterator
from typing import Any

import lance
import pyarrow as pa
import pytest
from byo_scenario import CATALOG, DEX, Identity, ok, vended_store
from commit_feed import Cursor, follow, lance_facet, lineage_event
from commit_feed import head as feed_head
from lance.optimize import Compaction
from scratch_tenant import Tenant, provisioned


#: The person being erased, unique so that a byte search of storage finds nothing else.
SUBJECT = f"subject-{uuid.uuid4().hex[:12]}"
PREDICATE = f"pii = '{SUBJECT}'"

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.byo_erasure,
    pytest.mark.skipif(not (CATALOG and DEX), reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"),
]


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("erasure", grants=("writer", "maintainer"))


def _people(names: list[str]) -> pa.Table:
    return pa.table({"pii": pa.array(names), "note": pa.array([f"note about {name}" for name in names])})


def _verify(identity: Identity, table: str, obligation_id: str) -> dict[str, Any]:
    return ok(identity.http.post(f"{CATALOG}/management/v1/table/{table}/erasure/{obligation_id}/verify", json={"predicate": PREDICATE}, timeout=300))


def _authored(rows: list[dict[str, Any]]) -> dict[int, str]:
    """The author of each version the feed's rows name. A write carries its facets on the run, and a definition change, such
    as an index built or dropped, on the dataset."""
    authored: dict[int, str] = {}
    for row in rows:
        event = lineage_event(row)
        facets = (event.get("run") or event.get("dataset") or {}).get("facets") or {}
        version = lance_facet(row).get("version")
        if version is not None:
            authored[int(version)] = str((facets.get("rask_author") or {}).get("sub"))
    return authored


def _authors_of(identity: Identity, *, since: Cursor, table: str, versions: set[int]) -> dict[int, str]:
    """The author the feed names for each of `versions` of `table`, waiting until it has shown them all."""
    rows, _ = follow(identity, since=since, table=table, until=lambda rows: versions <= set(_authored(rows)))
    authors = _authored(rows)
    return {version: authors[version] for version in sorted(versions)}


def _objects_holding(identity: Identity, table_id: list[str], needle: bytes) -> list[str]:
    """Every object under the table's prefix whose bytes hold `needle`, read on the credential the catalog vends."""
    store, bucket, prefix = vended_store(identity, table_id)
    holding: list[str] = []
    for page in store.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/"):
        for item in page.get("Contents", []):
            if needle in store.get_object(Bucket=bucket, Key=item["Key"])["Body"].read():
                holding.append(str(item["Key"]).removeprefix(f"{prefix}/"))
    return holding


def test_a_job_rewrites_every_surface_and_the_catalog_releases_what_it_verifies(tenant: Tenant) -> None:
    admin, job = tenant.admin, tenant.job
    table_id = [*tenant.namespace.split("$"), "people"]
    table = "$".join(table_id)
    owner = admin.namespace()
    lance.write_dataset(
        _people(["ann", SUBJECT, "ben"]), namespace_client=owner, table_id=table_id, mode="create", data_storage_version="2.2", enable_stable_row_ids=True
    )
    lance.write_dataset(_people(["cat", "dan"]), namespace_client=owner, table_id=table_id, mode="append")
    lance.dataset(namespace_client=owner, table_id=table_id).create_scalar_index("pii", index_type="BTREE", name="pii_idx")
    before = lance.dataset(namespace_client=owner, table_id=table_id).version
    start = feed_head(job)

    recorded = admin.http.post(f"{CATALOG}/management/v1/table/{table}/erasure", json={"predicate": PREDICATE}, timeout=120)
    assert recorded.status_code == 202, recorded.text
    obligation = recorded.json()
    assert (obligation["state"], lance.dataset(namespace_client=owner, table_id=table_id).version) == ("open", before)

    # The job deletes the rows and drops the index but does not compact, and the obligation names what is still owed.
    stock = job.namespace()
    head = lance.dataset(namespace_client=stock, table_id=table_id)
    ids = head.to_table(columns=[], filter=PREDICATE, with_row_id=True).column("_rowid").to_pylist()
    head.delete(f"_rowid IN ({', '.join(str(row_id) for row_id in ids)})")
    lance.dataset(namespace_client=stock, table_id=table_id).drop_index("pii_idx")
    owed = _verify(job, table, obligation["obligation_id"])
    failed = [s["surface"] for s in owed["obligation"]["open_surfaces"] if s["outcome"] == "failed" and s["surface"] != "verify"]
    assert (owed["obligation"]["state"], failed) == ("open", ["compact:main"]), owed["obligation"]["open_surfaces"]

    # A threshold of 0 rewrites every fragment that holds a deleted row.
    head = lance.dataset(namespace_client=stock, table_id=table_id)
    Compaction.commit(head, [task.execute(head) for task in Compaction.plan(head, {"materialize_deletions_threshold": 0.0}).tasks])
    released = _verify(job, table, obligation["obligation_id"])
    assert (released["obligation"]["state"], released["report"]["complete"]) == ("released", True), released["report"]["surfaces"]
    lance.dataset(namespace_client=stock, table_id=table_id).create_scalar_index("pii", index_type="BTREE", name="pii_idx")

    # The job's five commits: the delete, the index drop, the compaction's reservation and rewrite, and the new index.
    after = lance.dataset(namespace_client=owner, table_id=table_id).version
    authors = _authors_of(job, since=start, table=table, versions=set(range(before + 1, after + 1)))
    assert (len(authors), set(authors.values())) == (5, {job.principal}), authors

    listed = []
    token: str | None = None
    while True:  # A page may be empty while a token follows it.
        page = ok(job.http.get(f"{CATALOG}/management/v1/erasures", params={"limit": 1000} | ({"page_token": token} if token else {}), timeout=30))
        listed += page["obligations"]
        if not (token := page.get("page_token")):
            break
    assert [(entry["state"], entry["overdue"]) for entry in listed if entry["obligation_id"] == obligation["obligation_id"]] == [("released", False)]
    assert _objects_holding(admin, table_id, SUBJECT.encode()) == []
    assert sorted(lance.dataset(namespace_client=owner, table_id=table_id).to_table().column("pii").to_pylist()) == ["ann", "ben", "cat", "dan"]
