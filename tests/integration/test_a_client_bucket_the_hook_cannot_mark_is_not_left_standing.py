"""`scripts/rustfs_admin.py` creates a client's bucket and then marks it. When the mark fails it removes the bucket, because
every later run refuses an unmarked one.

The store is moto with a tagging call that fails once: RustFS 1.0.3 refuses no tag value, so it cannot stage this.
"""

import uuid
from pathlib import Path

import boto3
import pytest
from botocore.exceptions import ClientError

from tests.script_module import script


def test_a_bucket_whose_mark_is_refused_is_removed_and_the_next_run_makes_it(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rustfs_admin = script("rustfs_admin", monkeypatch)
    secret = tmp_path / "root-secret"
    secret.write_text("moto-never-checks")
    bucket = f"client-{uuid.uuid4().hex[:10]}"
    plan = rustfs_admin.Plan(endpoint=moto_url, root_access_key="root", root_secret_file=secret, buckets=(), client_buckets={bucket: "client"}, policies={})
    store = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="root", aws_secret_access_key="moto-never-checks", region_name="us-east-1")
    refusals = [ClientError({"Error": {"Code": "InternalError"}}, "PutBucketTagging")]

    def refuse_once(**_: object) -> None:
        if refusals:
            raise refusals.pop()

    store.meta.events.register("before-call.s3.PutBucketTagging", refuse_once)
    monkeypatch.setattr(rustfs_admin, "_s3", lambda _plan, _secret: store)

    with pytest.raises(rustfs_admin.ProvisionError, match=f"PutBucketTagging {bucket} refused: InternalError"):
        rustfs_admin.provision(plan)
    left = bucket in {entry["Name"] for entry in store.list_buckets()["Buckets"]}
    rustfs_admin.provision(plan)

    assert left is False, "the bucket the run could not mark was left standing"
    assert store.get_bucket_tagging(Bucket=bucket)["TagSet"] == [{"Key": "rask.client", "Value": "client"}]
