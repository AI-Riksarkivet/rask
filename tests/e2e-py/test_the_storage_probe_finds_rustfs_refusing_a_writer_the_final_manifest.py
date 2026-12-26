"""RustFS lets a writer's credential stage a manifest and refuses it the final one, which only the catalog may write.

The writer's policy allows `_versions/*.manifest-*` and denies `*.manifest`. A name that matches both is refused only by a
store that puts a Deny above an Allow. Run by `make rustfs-provisioning`, since moto enforces no session policy.
"""

import json
import uuid
from collections.abc import Sequence

import boto3
import pytest
from pydantic import SecretStr
from throwaway_rustfs import ThrowawayStore, admin, canned_policy, s3_client

from catalog.core.vending import ReclaimScope, SessionTier, VendedSession, build_session_policy, split_s3_location
from catalog.services.storage_probe import run_scope_probe
from catalog.services.vend_probe import summarize_probe
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.options import StorageOptions


pytestmark = pytest.mark.rustfs_provisioning


class _StsVendor:
    """A `CredentialVendor` that vends sessions of the store's own STS, under the policy the catalog builds."""

    def __init__(self, store: ThrowawayStore, access_key: str, secret_key: str) -> None:
        self._store = store
        self._sts = boto3.client("sts", endpoint_url=store.endpoint, aws_access_key_id=access_key, aws_secret_access_key=secret_key, region_name="us-east-1")

    def vend(
        self,
        *,
        table_location: str,
        tier: SessionTier,
        session_name: str,
        bases: Sequence[str] = (),
        data_directories: Sequence[str] = (),
        branch: str = "",
    ) -> VendedSession | None:
        bucket, prefix = split_s3_location(table_location)
        policy = build_session_policy(bucket, prefix, tier)
        issued = self._sts.assume_role(
            RoleArn="arn:aws:iam::123456789012:role/probe", RoleSessionName=session_name, Policy=json.dumps(policy, separators=(",", ":")), DurationSeconds=900
        )["Credentials"]
        return VendedSession(
            key_pair=S3KeyPair(
                access_key_id=issued["AccessKeyId"], secret_access_key=SecretStr(issued["SecretAccessKey"]), session_token=SecretStr(issued["SessionToken"])
            ),
            endpoint=self._store.endpoint,
            region="us-east-1",
            expires_at_millis=1,
        )

    def vend_reclaim(self, scope: ReclaimScope, *, session_name: str) -> VendedSession | None:
        raise AssertionError("the storage probe vends no reclaim")

    def policy_characters(self, *, table_location: str, tier: SessionTier, bases: Sequence[str] = (), data_directories: Sequence[str] = ()) -> int | None:
        raise AssertionError("the storage probe registers no table")

    def store_options(self) -> StorageOptions | None:
        raise AssertionError("the storage probe answers no client")


def test_the_probe_finds_rustfs_refusing_a_writer_the_final_manifest_and_every_ref(rustfs_store: ThrowawayStore) -> None:
    suffix = uuid.uuid4().hex[:8]
    bucket, parent, secret, policy = f"wh-{suffix}", f"catalog{suffix}", uuid.uuid4().hex, f"rask-probe-parent-{suffix}"
    s3_client(rustfs_store, rustfs_store.root_access_key, rustfs_store.root_secret()).create_bucket(Bucket=bucket)
    store_admin = admin(rustfs_store)
    store_admin.put("add-canned-policy", {"name": policy}, canned_policy("catalog").encode())
    store_admin.put("add-user", {"accessKey": parent}, json.dumps({"secretKey": secret, "status": "enabled"}).encode())
    store_admin.put("set-user-or-group-policy", {"policyName": policy, "userOrGroup": parent, "isGroup": "false"}, b"")

    checks = run_scope_probe(f"s3://{bucket}", vendor=_StsVendor(rustfs_store, parent, secret), store_endpoint=rustfs_store.endpoint, session_name="probe")

    report = summarize_probe(checks)
    assert {check.name: (check.outcome, check.detail) for check in checks if check.outcome != "pass"} == {}
    assert (report.enforced, report.commit_safe, report.versions_guarded) == (True, True, True)
    left = s3_client(rustfs_store, parent, secret).list_objects_v2(Bucket=bucket).get("Contents", [])
    assert [item["Key"] for item in left] == [], "the probe left objects in the warehouse's bucket"
