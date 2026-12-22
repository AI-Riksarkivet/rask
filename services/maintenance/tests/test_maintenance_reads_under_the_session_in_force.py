"""Maintenance holds no store key. It exchanges its token for a session, whose access key is refused without the token.

The trash purge runs only on a drift report that could check everything, so a refused listing of buckets stops every purge.
The store here is a moto server that enforces IAM.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto.server import ThreadedMotoServer
from pydantic import BaseModel
from tests.moto_iam import iam_enforced
from tests.postgres_fixtures import OpenedPool

from lakehouse.process.supervision import Supervisor
from lakehouse.storage.store_session import start_store_session
from maintenance.core.config import MaintenanceSettings
from maintenance.services.reconcile import Reconciled, reconcile


#: What maintenance's policy lets it read: every bucket's name, and every object.
READ_THE_ESTATE = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": ["s3:ListAllMyBuckets"], "Resource": ["arn:aws:s3:::*"]},
        {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"], "Resource": ["arn:aws:s3:::*", "arn:aws:s3:::*/*"]},
    ],
}


class Store(BaseModel):
    """The moto server, the bucket maintenance sweeps, a bucket no warehouse claims, and maintenance's role."""

    url: str
    swept: str
    orphan: str
    #: When the orphan bucket was made, as the store lists it.
    orphan_made: datetime
    role_arn: str


@pytest.fixture
def store() -> Iterator[Store]:
    """Built for each test, since moto's IAM switch is global to the process. It goes on once the buckets and role exist."""
    suffix = uuid.uuid4().hex[:10]
    server = ThreadedMotoServer(port=0)
    server.start()
    host, port = server.get_host_and_port()
    url = f"http://{host}:{port}"
    clients: dict[str, Any] = {"endpoint_url": url, "aws_access_key_id": "test", "aws_secret_access_key": "test", "region_name": "us-east-1"}
    s3, iam = boto3.client("s3", **clients), boto3.client("iam", **clients)
    swept, orphan = f"swept-{suffix}", f"orphan-{suffix}"
    for bucket in (swept, orphan):
        s3.create_bucket(Bucket=bucket)
    role = f"maintenance-{suffix}"
    iam.create_role(RoleName=role, AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": []}))
    iam.put_role_policy(RoleName=role, PolicyName="read-the-estate", PolicyDocument=json.dumps(READ_THE_ESTATE))
    orphan_made = next(bucket["CreationDate"] for bucket in s3.list_buckets()["Buckets"] if bucket["Name"] == orphan)
    with iam_enforced():
        yield Store(url=url, swept=swept, orphan=orphan, orphan_made=orphan_made, role_arn=f"arn:aws:iam::123456789012:role/{role}")
    server.stop()


#: The report leaves a bucket younger than this request deadline to the next sweep, since its warehouse may still be in the
#: making.
_DEADLINE_S = 0.05
#: How long the test waits at most for its orphan bucket to age past that deadline.
_AGEING_BOUND_S = 5.0


async def _aged_past(made: datetime, seconds: float) -> None:
    """Returns once `made` is more than `seconds` ago, and raises `TimeoutError` after `_AGEING_BOUND_S`."""
    async with asyncio.timeout(_AGEING_BOUND_S):
        while datetime.now(UTC) - made <= timedelta(seconds=seconds):
            await asyncio.sleep(0.01)


def _settings(store: Store, tmp_path: Path) -> MaintenanceSettings:
    """Maintenance's settings on `store`, with a token file it exchanges for the role."""
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    return MaintenanceSettings(
        s3_bucket=store.swept,
        s3_endpoint=store.url,
        s3_web_identity_token_file=token,
        s3_sts_endpoint=store.url,
        s3_assume_role_arn=store.role_arn,
    )


@pytest.mark.asyncio
async def test_the_drift_report_lists_the_stores_buckets_under_the_services_session(store: Store, tmp_path: Path, opened_maintenance_pool: OpenedPool) -> None:
    settings = _settings(store, tmp_path).model_copy(update={"catalog_request_deadline_s": _DEADLINE_S})
    await _aged_past(store.orphan_made, _DEADLINE_S)
    async with Supervisor() as loops:
        session = await start_store_session(settings.web_identity, session_name="maintenance", duration_seconds=settings.s3_session_seconds, loops=loops)
        assert session is not None, "a service projecting a token holds a session"
        try:
            # Runs on a thread of its own, so that this loop can go on renewing the session.
            def reconciled() -> Reconciled:
                return opened_maintenance_pool.run(reconcile, settings, control_root=f"s3://{store.swept}", namespace_root=f"s3://{store.swept}")

            report = (await asyncio.to_thread(reconciled)).report
        finally:
            await session.stop()

    unread = [note.reason for note in report.unavailable if note.category == "orphan_buckets"]
    # moto keeps one store for the whole process, so the buckets of other tests are listed too.
    found = [orphan.bucket for orphan in report.orphan_buckets if orphan.bucket in {store.swept, store.orphan}]
    assert (unread, found) == ([], [store.orphan])
