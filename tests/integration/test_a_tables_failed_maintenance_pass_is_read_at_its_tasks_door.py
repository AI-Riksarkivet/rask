"""The catalog tells how the last maintenance pass on a table went.

The answer never repeats the text of a failure, which could name a location in the store.
"""

import asyncio
import uuid
from collections.abc import Iterator
from time import time_ns
from typing import cast
from urllib.parse import quote

import boto3
import httpx
import psycopg
import pyarrow as pa
import pytest
from nats.aio.client import Client
from nats.aio.msg import Msg
from psycopg import sql

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.naming import UUID_PROPERTY
from maintenance.core.config import MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import table_pass
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import TASK_CONSUMER, TASKS_STREAM, Task
from maintenance.services.table_pass import TableTask
from maintenance.services.tasks import running_worker
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, described_by, maintain_tier_door
from tests.live_server import serve
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import ROLES, PostgresDatabase


_TABLE = "lance_catalog$db$t"


class _OneDelivery:
    """The bus, holding one task that it has delivered once more than the worker allows, and nothing else."""

    def __init__(self, task: Task, *, delivered: int) -> None:
        reply = f"$JS.ACK.{TASKS_STREAM}.{TASK_CONSUMER}.{delivered}.1.{delivered}.{time_ns()}.0"
        self._waiting = [Msg(cast("Client", self), subject=task.subject("task"), reply=reply, data=task.model_dump_json().encode())]
        self.said: list[bytes] = []
        self.ended = asyncio.Event()

    async def pulled(self, stream: str, consumer: str, *, wait: float, answered_within: float) -> Msg | None:
        del consumer, wait, answered_within
        if stream == TASKS_STREAM and self._waiting:
            return self._waiting.pop()
        await self.ended.wait()
        await asyncio.sleep(0)
        return None

    async def told(self, msg: Msg, said: bytes, *, within: float) -> bool:
        del msg, within
        self.said.append(said)
        self.ended.set()
        return True

    async def bind_claims(self) -> None:
        return None

    async def schedule_every(self, task: Task, cadence: str) -> None:
        del task, cadence

    async def schedule_at(self, task: Task, at: object) -> None:
        del task, at

    async def stream_state(self, stream: str) -> None:
        raise QueueUnavailableError(stream)

    async def consumer_state(self, stream: str, durable: str) -> None:
        raise QueueUnavailableError(f"{stream} {durable}")

    async def close(self) -> None:
        return None


class _Estate:
    """The catalog on a bucket of the test's own, and maintenance on the same store and database."""

    def __init__(self, url: str, client: httpx.Client, bucket: str, maintenance: OpenedPool) -> None:
        self.client = client
        self.bucket = bucket
        self.pool = maintenance
        self.maintenance = maintenance.database
        self.s3 = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        self.settings = MaintenanceSettings.model_validate(
            {
                "s3_endpoint": url,
                "s3_access_key_id": "test",
                "s3_secret_access_key": "test",
                "s3_bucket": bucket,
                "control_root": f"s3://{bucket}",
                "catalog_url": CATALOG_URL,
                "bus": {"RASK_BUS_URL": "nats://bus.test:4222", "RASK_BUS_USER": "maintenance-worker"},
                "min_versions_to_expire": 1,
            }
        )

    def make(self) -> tuple[str, str]:
        """Creates the table and returns its uuid and location."""
        assert self.client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
        created = self.write("create")
        described = self.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/describe", json={}).json()
        return str(described["properties"][UUID_PROPERTY]), str(created["location"])

    def write(self, door: str) -> dict[str, object]:
        """Writes one version of the table through the door `create` or `insert`."""
        rows = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())}))
        answer = self.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/{door}", content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
        return answer.json()

    def passed(self, table_uuid: str, location: str, *, datasets: bool = True, vended: bool = True) -> None:
        """Runs maintenance's pass on the table.

        Args:
            datasets: False when the pass is expected to stop before it looked at any dataset.
            vended: False when the catalog refuses the pass its credential.
        """
        with maintain_tier_door(described_by(self.client)) as doors:
            if not vended:
                doors["vend"].mock(return_value=httpx.Response(403, json={"code": 15, "detail": "not a maintainer"}))
            outcome = table_pass.run_table_pass(TableTask(uuid=table_uuid, location=location), self.settings, database=self.maintenance)
        assert outcome.ended is None and bool(outcome.results) is datasets, outcome

    def tasks(self) -> dict[str, object]:
        answer = self.client.get(f"/management/v1/table/{quote(_TABLE, safe='$')}/tasks")
        assert answer.status_code == 200, answer.text
        return answer.json()

    def bytes_stored(self, location: str) -> int:
        """Returns the bytes the bucket holds under `location`."""
        listed = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=f"{location.removeprefix(f's3://{self.bucket}/').rstrip('/')}/")
        return sum(item["Size"] for item in listed["Contents"])

    def last_pass(self, *keys: str) -> dict[str, object]:
        """Returns what the catalog answers about the last pass for `keys`, and `None` for a key it leaves out."""
        last = self.tasks().get("maintenance") or {}
        assert isinstance(last, dict)
        return {key: last.get(key) for key in keys}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, opened_maintenance_pool: OpenedPool) -> Iterator[_Estate]:
    bucket = f"maintained-{uuid.uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=bucket)
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with serve(app) as url, httpx.Client(base_url=url, timeout=120) as client:
        yield _Estate(moto_url, client, bucket, opened_maintenance_pool)
    get_settings.cache_clear()


def test_a_failed_pass_is_read_at_the_tables_tasks_door_until_a_pass_succeeds(estate: _Estate, postgres_database: PostgresDatabase) -> None:
    """Two passes fail because the table's manifest is damaged, and one succeeds once it is repaired.

    The last pass may not read the maintenance policies, so it fails before it looks at the table.
    """
    table_uuid, location = estate.make()
    assert estate.tasks() == {"trash": []}, "no pass ran on the table yet"

    prefix = f"{location.removeprefix(f's3://{estate.bucket}/').rstrip('/')}/_versions/"
    (manifest,) = [item["Key"] for item in estate.s3.list_objects_v2(Bucket=estate.bucket, Prefix=prefix)["Contents"]]
    held = estate.s3.get_object(Bucket=estate.bucket, Key=manifest)["Body"].read()
    estate.s3.put_object(Bucket=estate.bucket, Key=manifest, Body=b"not a manifest")
    estate.passed(table_uuid, location)
    estate.passed(table_uuid, location)
    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        # A reason left in the row by an earlier pass must not be shown beside a failure.
        superuser.execute("UPDATE rask.maintenance_outcomes SET declined_by = 'vend_denied'")

    assert estate.last_pass("outcome", "declined_by", "failed_at", "summary", "consecutive_failures") == {
        "outcome": "failed",
        "declined_by": None,
        "failed_at": "open",
        "summary": "maintenance could not open the table",
        "consecutive_failures": 2,
    }
    (error_class,) = estate.last_pass("error_class").values()
    assert isinstance(error_class, str) and error_class.isidentifier(), error_class
    assert estate.bucket not in str(estate.tasks()), "the door names no location"

    estate.s3.put_object(Bucket=estate.bucket, Key=manifest, Body=held)
    estate.passed(table_uuid, location)
    assert estate.last_pass("outcome", "failed_at", "error_class", "summary", "consecutive_failures") == {
        "outcome": "ok",
        "failed_at": None,
        "error_class": None,
        "summary": "the last maintenance pass completed",
        "consecutive_failures": 0,
    }

    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        superuser.execute(sql.SQL("REVOKE SELECT ON rask.maintenance_policies FROM {}").format(sql.Identifier(ROLES.maintenance)))
        try:
            estate.passed(table_uuid, location, datasets=False)
        finally:
            superuser.execute(sql.SQL("GRANT SELECT ON rask.maintenance_policies TO {}").format(sql.Identifier(ROLES.maintenance)))
    assert estate.last_pass("outcome", "failed_at", "error_class", "summary", "consecutive_failures") == {
        "outcome": "failed",
        "failed_at": "pass",
        "error_class": "ReadingsUnread",
        "summary": "the maintenance pass failed before it had passed every dataset of the table",
        "consecutive_failures": 1,
    }


def test_a_pass_that_declined_the_table_is_read_with_its_reason_beside_the_last_removal(estate: _Estate, postgres_database: PostgresDatabase) -> None:
    """The catalog refuses the first pass its credential, and the third comes too soon for the table's policy, so only the
    second removes a version."""
    table_uuid, location = estate.make()
    seeding.put_policy(postgres_database.url, {"kind": "table", "id": _TABLE, "uuid": table_uuid, "retain_versions": 1, "compact_interval_hours": 24})
    estate.write("insert")

    read, removals, passed_at, stored = [], [], [], [estate.bytes_stored(location)]
    for vended in (False, True, True):
        estate.passed(table_uuid, location, vended=vended)
        read.append(tuple(estate.last_pass("outcome", "declined_by", "consecutive_failures").values()))
        removals.append(estate.last_pass("last_removal")["last_removal"])
        passed_at.append(estate.last_pass("attempted_at")["attempted_at"])
        stored.append(estate.bytes_stored(location))

    assert read == [("declined", "vend_denied", 0), ("ok", None, 0), ("declined", "policy_interval", 0)]
    removed = {"at": passed_at[1], "versions": 1, "bytes": stored[1] - stored[2]}
    assert removals == [None, removed, removed], "a pass that removed nothing changed what the last removal is"


def test_a_pass_whose_every_worker_died_is_read_as_failed(estate: _Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """A worker that dies records nothing. The worker that gives the task up records the failure, or the table would go on
    showing its last good pass."""
    table_uuid, location = estate.make()
    estate.passed(table_uuid, location)
    assert estate.last_pass("outcome") == {"outcome": "ok"}

    async def ended() -> list[bytes]:
        task = Task(kind="table", uuid=table_uuid, location=location)
        bus = _OneDelivery(task, delivered=estate.settings.task_max_deliver + 1)

        async def connect(*_args: object, **_kwargs: object) -> TaskQueue:
            return cast("TaskQueue", bus)

        monkeypatch.setattr(TaskQueue, "connect", connect)
        worker = running_worker(
            estate.settings, ready=lambda: True, emitter=NoopEmitter(), control=NoopControlEmitter(), secrets=None, database=estate.maintenance
        )
        async with worker:
            await bus.ended.wait()
        return bus.said

    assert estate.pool.loop.call(ended) == [Msg.Ack.Term]
    assert estate.last_pass("outcome", "failed_at", "error_class", "consecutive_failures") == {
        "outcome": "failed",
        "failed_at": "pass",
        "error_class": "WorkerLost",
        "consecutive_failures": 1,
    }
