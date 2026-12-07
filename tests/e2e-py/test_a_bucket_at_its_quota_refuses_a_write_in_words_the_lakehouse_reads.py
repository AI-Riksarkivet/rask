"""A bucket at its quota refuses a write in the words the lakehouse reads as a full store, on a real RustFS (ADR 0234).

A warehouse's byte quota is the platform store's: the lakehouse counts no bytes and sets no quota. What it owes a client
is the answer: a write through the catalog's own doors that the store refuses at its quota is 507, never the 500 of a
crash (`lakehouse.problems.ns_errors.store_full`). That answer is chosen by reading the failure's text
(`lakehouse.storage.outage.reads_as_store_full`), so the words are the store's to change with any release, and moto
enforces no quota. This lane holds them to what RustFS says.

A store that has not yet measured the bucket refuses every write to it 503 ("Bucket quota check temporarily
unavailable, please retry": RustFS fails closed until its scanner has the bucket's usage, measured 2026-12-07 on a store
booted seconds before). That is an outage, which the lakehouse answers 503 for, and this test waits it out first.

Run by `dagger call rustfs-provisioning` (`make rustfs-provisioning`) against the throwaway RustFS it binds.
"""

import json
import os
import time
import uuid

import lance
import pyarrow as pa
import pytest
from botocore.exceptions import ClientError
from pydantic import SecretStr
from throwaway_rustfs import ThrowawayStore, admin, s3_client

from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.outage import reads_as_store_full, reads_as_store_outage


pytestmark = pytest.mark.rustfs_provisioning

_QUOTA_BYTES = 1024 * 1024
#: How long the store is given to measure a new bucket before its quota check answers.
_USAGE_WAIT_SECONDS = 240


def _wait_for_the_quota_check(root, bucket: str) -> None:  # noqa: ANN001 — boto3's client type is generated at runtime
    """Return once the store admits a small object to ``bucket``, having refused it 503 while its usage was unmeasured."""
    deadline = time.monotonic() + _USAGE_WAIT_SECONDS
    while True:
        try:
            root.put_object(Bucket=bucket, Key="measured", Body=b"x")
        except ClientError as pending:
            assert reads_as_store_outage(pending), pending
            assert time.monotonic() < deadline, f"the store's quota check still answers {pending} after {_USAGE_WAIT_SECONDS}s"
            time.sleep(2)
        else:
            root.delete_object(Bucket=bucket, Key="measured")
            return


def test_a_write_past_a_buckets_hard_quota_is_refused_and_reads_as_a_full_store_not_an_outage(rustfs_store: ThrowawayStore) -> None:
    bucket = f"wh-quota-{uuid.uuid4().hex[:8]}"
    root = s3_client(rustfs_store, rustfs_store.root_access_key, rustfs_store.root_secret())
    root.create_bucket(Bucket=bucket)
    admin(rustfs_store).put(f"quota/{bucket}", {}, json.dumps({"quota": _QUOTA_BYTES, "quota_type": "hard"}).encode())
    _wait_for_the_quota_check(root, bucket)
    keys = S3KeyPair(access_key_id=rustfs_store.root_access_key, secret_access_key=SecretStr(rustfs_store.root_secret()))
    options = lance_storage_options(rustfs_store.endpoint, keys, "us-east-1").in_clear()
    # Random bytes, so the data file Lance writes is as large as its rows: four times the quota.
    rows = pa.table({"payload": pa.array([os.urandom(_QUOTA_BYTES) for _ in range(4)])})

    with pytest.raises(OSError, match="Bucket quota exceeded") as refused:
        lance.write_dataset(rows, f"s3://{bucket}/t", storage_options=options, data_storage_version="2.2", enable_stable_row_ids=True)

    assert (reads_as_store_full(refused.value), reads_as_store_outage(refused.value)) == (True, False), str(refused.value)
    assert root.list_objects_v2(Bucket=bucket).get("KeyCount") == 0, "the refused write left an object in the bucket"
