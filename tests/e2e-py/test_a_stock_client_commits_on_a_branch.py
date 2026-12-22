"""A job with the `writer` relation appends, deletes and updates on a table's branch with stock pylance.

It stages each commit under `tree/<branch>/` on the credential the catalog vends, and the catalog checks and finishes it at
`version/create`.
"""

from collections.abc import Iterator
from typing import Any

import lance
import lance_namespace
import pyarrow as pa
import pytest
from botocore.exceptions import ClientError
from byo_scenario import CATALOG, DEX, Identity, vended_store
from scratch_tenant import Tenant, provisioned


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.byo_branch,
    pytest.mark.skipif(not (CATALOG and DEX), reason="set LANCE_E2E_CATALOG_URL and LANCE_E2E_DEX (a deployed estate)"),
]

#: Makes `id` the table's primary key. Lance does not enforce it, and the catalog checks every commit against it.
_PRIMARY_KEY = {"lance-schema:unenforced-primary-key": "true"}


@pytest.fixture(scope="module")
def tenant() -> Iterator[Tenant]:
    yield from provisioned("branch", grants=("writer",))


def _keyed(ids: list[int], values: list[str]) -> pa.Table:
    schema = pa.schema([pa.field("id", pa.int64(), nullable=False, metadata=_PRIMARY_KEY), pa.field("v", pa.string())])
    return pa.table({"id": ids, "v": values}, schema=schema)


def _rows(dataset: lance.LanceDataset) -> list[tuple[int, str]]:
    table = dataset.to_table().sort_by("id")
    return list(zip(table["id"].to_pylist(), table["v"].to_pylist(), strict=True))


def _branch(identity: Identity, table_id: list[str]) -> lance.LanceDataset:
    """The newest version of the branch `work`, opened with stock pylance."""
    return lance.dataset(namespace_client=identity.namespace(), table_id=table_id).checkout_version(("work", None))


def _staged_manifests(store: Any, bucket: str, versions: str) -> list[str]:
    """The keys of the staged manifests (`<n>.manifest-<uuid>`) under `versions`."""
    listed = store.list_objects_v2(Bucket=bucket, Prefix=versions).get("Contents", [])
    return [str(item["Key"]) for item in listed if ".manifest-" in str(item["Key"])]


def _put_refused(store: Any, bucket: str, key: str) -> str:
    """The store's error code for a put of `key` on the vended credential, or `""` when the put lands."""
    try:
        store.put_object(Bucket=bucket, Key=key, Body=b"not a manifest")
    except ClientError as exc:
        return str(exc.response.get("Error", {}).get("Code", ""))
    return ""


def test_a_stock_client_commits_on_a_branch_and_main_is_unchanged(tenant: Tenant) -> None:
    admin, job = tenant.admin, tenant.job
    table_id = [*tenant.namespace.split("$"), "people"]
    table = "$".join(table_id)
    lance.write_dataset(
        _keyed([1, 2, 3], ["a", "b", "c"]),
        namespace_client=admin.namespace(),
        table_id=table_id,
        mode="create",
        data_storage_version="2.2",
        enable_stable_row_ids=True,
    )
    admin.namespace().create_table_branch(lance_namespace.CreateTableBranchRequest(id=table_id, name="work"))

    lance.write_dataset(_keyed([4], ["d"]), _branch(job, table_id), mode="append")
    _branch(job, table_id).delete("id = 2")
    _branch(job, table_id).update({"v": "'A'"}, where="id = 1")
    work = _branch(job, table_id)
    assert (work.version, _rows(work)) == (4, [(1, "A"), (3, "c"), (4, "d")])
    main = lance.dataset(namespace_client=job.namespace(), table_id=table_id)
    assert (main.version, _rows(main)) == (1, [(1, "a"), (2, "b"), (3, "c")])

    # The branch already holds this key, so the catalog refuses the commit and the branch stays at its version.
    with pytest.raises(OSError):
        lance.write_dataset(_keyed([1], ["again"]), _branch(job, table_id), mode="append")
    store, bucket, prefix = vended_store(job, table_id)
    prefix = prefix.strip("/")
    (staged,) = _staged_manifests(store, bucket, f"{prefix}/tree/work/_versions/")
    answer = job.http.post(f"{CATALOG}/v1/table/{table}/version/create", json={"version": 5, "branch": "work", "manifest_path": staged}, timeout=60)
    assert (answer.status_code, answer.json().get("code")) == (400, 13), answer.text
    assert _branch(job, table_id).version == 4

    # Only the catalog may write a final manifest or a ref, so the store refuses the writer's credential both.
    assert _put_refused(store, bucket, f"{prefix}/tree/work/_versions/{(1 << 64) - 1 - 9}.manifest") == "AccessDenied"
    assert _put_refused(store, bucket, f"{prefix}/_refs/branches/forged.json") == "AccessDenied"
