"""The lakehouse recognises RustFS's refusal of a write past a bucket's quota as a full store.

The catalog answers such a write 507 by reading the text of the store's error, which a RustFS release may change. Run by
`make rustfs-provisioning`.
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
    """Return once the store admits a small object: RustFS refuses every write 503 until it has measured a new bucket."""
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
    # Random bytes do not compress, so the data file is four times the quota.
    rows = pa.table({"payload": pa.array([os.urandom(_QUOTA_BYTES) for _ in range(4)])})

    with pytest.raises(OSError, match="Bucket quota exceeded") as refused:
        lance.write_dataset(rows, f"s3://{bucket}/t", storage_options=options, data_storage_version="2.2", enable_stable_row_ids=True)

    assert (reads_as_store_full(refused.value), reads_as_store_outage(refused.value)) == (True, False), str(refused.value)
    assert root.list_objects_v2(Bucket=bucket).get("KeyCount") == 0, "the refused write left an object in the bucket"
