"""The catalog takes a bucket for a warehouse only when the bucket's `rask.warehouse` tag names that warehouse.

A bucket with no tag is taken when the create asks to adopt it, and one tagged for another warehouse never is. The catalog
reads and writes the tag on a real RustFS under the store policy the chart gives it, and is told under it whether a bucket
exists. Run by `make rustfs-provisioning`.
"""

import json
import secrets
import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError
from lance_namespace import NamespaceAlreadyExistsError
from pydantic import SecretStr
from throwaway_rustfs import ThrowawayStore, admin, canned_policy, s3_client

from catalog.services.warehouses import BUCKET_MARK, BucketClaim, bucket_is_missing, provision_bucket
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions


pytestmark = pytest.mark.rustfs_provisioning


def _mark(root: Any, bucket: str) -> str | None:  # noqa: ANN401 — boto3's client type is generated at runtime
    """The warehouse `bucket`'s mark names, read as the store's root; `None` on a bucket carrying no tag."""
    try:
        tags = root.get_bucket_tagging(Bucket=bucket)["TagSet"]
    except ClientError:
        return None
    return {tag["Key"]: tag["Value"] for tag in tags}.get(BUCKET_MARK)


def _refused(bucket: str, options: StorageOptions, claim: BucketClaim) -> bool:
    try:
        provision_bucket(bucket, options, warehouse_id="wh", claim=claim)
    except NamespaceAlreadyExistsError:
        return True
    return False


def test_a_bucket_is_taken_only_under_its_warehouses_mark(rustfs_store: ThrowawayStore) -> None:
    suffix = uuid.uuid4().hex[:8]
    made, found, foreign = f"made-{suffix}", f"found-{suffix}", f"foreign-{suffix}"
    root = s3_client(rustfs_store, rustfs_store.root_access_key, rustfs_store.root_secret())
    for bucket in (found, foreign):
        root.create_bucket(Bucket=bucket)
    root.put_bucket_tagging(Bucket=foreign, Tagging={"TagSet": [{"Key": BUCKET_MARK, "Value": "elsewhere"}]})
    user, secret, policy = f"catalog-{suffix}", secrets.token_hex(16), f"rask-test-catalog-{suffix}"
    store_admin = admin(rustfs_store)
    store_admin.put("add-canned-policy", {"name": policy}, canned_policy("catalog").encode())
    store_admin.put("add-user", {"accessKey": user}, json.dumps({"secretKey": secret, "status": "enabled"}).encode())
    store_admin.put("set-user-or-group-policy", {"policyName": policy, "userOrGroup": user, "isGroup": "false"}, b"")
    options = lance_storage_options(rustfs_store.endpoint, S3KeyPair(access_key_id=user, secret_access_key=SecretStr(secret)), "us-east-1")

    provision_bucket(made, options, warehouse_id="wh", claim=BucketClaim.MARKED)
    again = _refused(made, options, BucketClaim.MARKED)
    unadopted = _refused(found, options, BucketClaim.MARKED)
    left_unmarked = _mark(root, found)
    another = _refused(foreign, options, BucketClaim.ADOPT)
    provision_bucket(found, options, warehouse_id="wh-found", claim=BucketClaim.ADOPT)

    # The delete of a warehouse whose bucket is gone rests on this answer, and a policy could turn it into a refusal.
    missing = (bucket_is_missing(f"never-made-{suffix}", options), bucket_is_missing(made, options))

    assert missing == (True, False)
    assert (again, unadopted, left_unmarked, another) == (False, True, None, True)
    assert (_mark(root, made), _mark(root, found), _mark(root, foreign)) == ("wh", "wh-found", "elsewhere")
