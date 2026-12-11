"""RustFS keeps the mark the catalog puts on a warehouse's bucket, and the catalog takes no bucket without it, under the
canned policy the chart renders for the catalog ([[LH-633]]).

A bucket the catalog makes for a warehouse carries the bucket tag ``rask.warehouse`` naming it, and a bucket that stands
already is taken only on that mark: one nobody marked is refused unless the create adopts it, which writes the mark, and
one marked for another warehouse is refused even then (`catalog.services.warehouses.provision_bucket`). The catalog
reads the mark with `s3:GetBucketTagging` and writes it with `s3:PutBucketTagging`, which the policy here, the one the
provisioning hook writes for the catalog's ServiceAccount, read off the chart's render and bound to a user of the test's
own, must grant on RustFS.

Run by `dagger call rustfs-provisioning` (`make rustfs-provisioning`).
"""

import json
import secrets
import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError
from lance_namespace import NamespaceAlreadyExistsError
from pydantic import SecretStr
from throwaway_rustfs import ThrowawayStore, admin, s3_client

from catalog.services.warehouses import BUCKET_MARK, BucketClaim, provision_bucket
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from tests.chart.chart_render import DEFAULT_ARGS, render


pytestmark = pytest.mark.rustfs_provisioning


def _catalog_policy() -> str:
    """The document the provisioning hook writes for the catalog's ServiceAccount, as the render passes it."""
    hook = next(d for d in render(*DEFAULT_ARGS) if d.get("kind") == "Job" and "object-store-provisioning" in d["metadata"]["name"])
    args = hook["spec"]["template"]["spec"]["containers"][0]["args"]
    return next(arg.split("=", 1)[1] for arg in args if arg.startswith("system:serviceaccount:") and arg.split("=", 1)[0].endswith("-sa-catalog"))


def _mark(root: Any, bucket: str) -> str | None:  # noqa: ANN401 — boto3's client type is generated at runtime
    """The warehouse ``bucket``'s mark names, read as the store's root; ``None`` on a bucket carrying no tag."""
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
    store_admin.put("add-canned-policy", {"name": policy}, _catalog_policy().encode())
    store_admin.put("add-user", {"accessKey": user}, json.dumps({"secretKey": secret, "status": "enabled"}).encode())
    store_admin.put("set-user-or-group-policy", {"policyName": policy, "userOrGroup": user, "isGroup": "false"}, b"")
    options = lance_storage_options(rustfs_store.endpoint, S3KeyPair(access_key_id=user, secret_access_key=SecretStr(secret)), "us-east-1")

    provision_bucket(made, options, warehouse_id="wh", claim=BucketClaim.MARKED)
    again = _refused(made, options, BucketClaim.MARKED)
    unadopted = _refused(found, options, BucketClaim.MARKED)
    left_unmarked = _mark(root, found)
    another = _refused(foreign, options, BucketClaim.ADOPT)
    provision_bucket(found, options, warehouse_id="wh-found", claim=BucketClaim.ADOPT)

    assert (again, unadopted, left_unmarked, another) == (False, True, None, True)
    assert (_mark(root, made), _mark(root, found), _mark(root, foreign)) == ("wh", "wh-found", "elsewhere")
