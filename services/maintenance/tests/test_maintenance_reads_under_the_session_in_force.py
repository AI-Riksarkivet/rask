"""[[XC-084]] Maintenance reads the store under the session its token is exchanged for, the one in force at each read.

A session's access key signs only beside its token (`lance_docs/lance/guide/object_store.md` § S3 Configuration). The
store here is a moto server enforcing IAM: it resolves a session's access key through the token sent with it, so a key
sent without its token names no identity and is refused `InvalidAccessKeyId`, as RustFS refuses it, and so is a session
the store no longer holds, as RustFS refuses an expired one. Its signature check is off, as
`services/catalog/tests/conftest.py::two_stores` explains, and the token exchange is answered unsigned, as AWS answers
it. The session is exchanged at moto's STS through `lakehouse.storage.store_session`, as the deployed service's is.

* The drift report lists the store's buckets, as its route asks, with no bucket client: `orphan_buckets` reads every
  bucket the store holds, and the trash purge runs only on a report that checked every category, so a listing the store
  refuses blocks every purge.
* A replica handles a store event under the session in force when the event arrives, not the one held when the replica
  started: a session lives an hour, and a claim read signed with an expired one would hold no table's pass for the rest
  of the replica's life ([[LH-494]]).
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
from maintenance.services.queue_wire import Task
from maintenance.services.reconcile import Reconciled, reconcile


#: What maintenance's canned policy lets its own identity read: every bucket's name, and every object.
READ_THE_ESTATE = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow", "Action": ["s3:ListAllMyBuckets"], "Resource": ["arn:aws:s3:::*"]},
        {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation", "s3:GetObject"], "Resource": ["arn:aws:s3:::*", "arn:aws:s3:::*/*"]},
    ],
}


#: What the rig's own user may do, which seeds what the catalog would have written.
DO_ANYTHING = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}


class Store(BaseModel):
    """A moto server enforcing IAM, the bucket maintenance sweeps, a bucket nothing claims, the role its token maps to, and
    the access key of the rig's own user."""

    url: str
    swept: str
    orphan: str
    #: When the store says the orphan bucket was made, as the drift report reads it off the listing.
    orphan_made: datetime
    role_arn: str
    rig_key: str


@pytest.fixture
def store() -> Iterator[Store]:
    """The store, with IAM enforced once its buckets, its role and the rig's user exist; per test, since moto's gates are
    process-global."""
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
    rig = f"rig-{suffix}"
    iam.create_user(UserName=rig)
    iam.put_user_policy(UserName=rig, PolicyName="do-anything", PolicyDocument=json.dumps(DO_ANYTHING))
    rig_key = iam.create_access_key(UserName=rig)["AccessKey"]["AccessKeyId"]
    orphan_made = next(bucket["CreationDate"] for bucket in s3.list_buckets()["Buckets"] if bucket["Name"] == orphan)
    with iam_enforced():
        yield Store(url=url, swept=swept, orphan=orphan, orphan_made=orphan_made, role_arn=f"arn:aws:iam::123456789012:role/{role}", rig_key=rig_key)
    server.stop()


#: The request deadline the drift report's test runs under: the report leaves a bucket younger than it to the next sweep.
_DEADLINE_S = 0.05
#: How long the test waits at most for its orphan bucket to age past that deadline.
_AGEING_BOUND_S = 5.0


async def _aged_past(made: datetime, seconds: float) -> None:
    """Return once a bucket the store dates ``made`` is older than ``seconds``.

    Raises:
        TimeoutError: It is not, `_AGEING_BOUND_S` later.
    """
    async with asyncio.timeout(_AGEING_BOUND_S):
        while datetime.now(UTC) - made <= timedelta(seconds=seconds):
            await asyncio.sleep(0.01)


def _settings(store: Store, tmp_path: Path) -> MaintenanceSettings:
    """Maintenance's settings on ``store``: its token projected, exchanged at the store's STS for the role."""
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    return MaintenanceSettings(
        s3_bucket=store.swept,
        s3_endpoint=store.url,
        s3_web_identity_token_file=token,
        s3_sts_endpoint=store.url,
        s3_assume_role_arn=store.role_arn,
    )


class _Clock:
    """The session cache's clock, moved by the test."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _FollowUps:
    """The follow-ups a store event holds, with `TaskQueue.follow_up`'s signature."""

    def __init__(self) -> None:
        self.held: list[Task] = []

    async def follow_up(self, task: Task, at: datetime) -> bool:
        self.held.append(task)
        return True


@pytest.mark.asyncio
async def test_the_drift_report_lists_the_stores_buckets_under_the_services_session(store: Store, tmp_path: Path, opened_maintenance_pool: OpenedPool) -> None:
    # The report leaves a bucket younger than the catalog's request deadline to the next sweep, so the orphan is judged
    # once it is older than this one's.
    settings = _settings(store, tmp_path).model_copy(update={"catalog_request_deadline_s": _DEADLINE_S})
    await _aged_past(store.orphan_made, _DEADLINE_S)
    async with Supervisor() as loops:
        session = await start_store_session(settings.web_identity, session_name="maintenance", duration_seconds=settings.s3_session_seconds, loops=loops)
        assert session is not None, "a service projecting a token holds a session"
        try:
            # On the loop maintenance's pool runs on, from a thread of its own, so this loop goes on serving the session.
            def reconciled() -> Reconciled:
                return opened_maintenance_pool.run(reconcile, settings, control_root=f"s3://{store.swept}", namespace_root=f"s3://{store.swept}")

            report = (await asyncio.to_thread(reconciled)).report
        finally:
            await session.stop()

    unread = [note.reason for note in report.unavailable if note.category == "orphan_buckets"]
    # moto's backends are process-global, so another test's buckets on this worker are listed too.
    found = [orphan.bucket for orphan in report.orphan_buckets if orphan.bucket in {store.swept, store.orphan}]
    assert (unread, found) == ([], [store.orphan])
