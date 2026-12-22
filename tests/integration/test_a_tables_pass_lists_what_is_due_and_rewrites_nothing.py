"""Maintenance deletes old versions of a table and lists the table when it needs compacting.

It never compacts: a job of the user's own does that, and finds its work on the list.
"""

import json
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import cast

import boto3
import httpx
import lance
import psycopg
import pyarrow as pa
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import connect
from lance_namespace_urllib3_client.models import CreateNamespaceRequest, RegisterTableRequest
from pydantic import SecretStr

from lakehouse.database import Database
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.lineage_events import DatasetUuids, dataset_uuids
from lakehouse.naming import UUID_PROPERTY
from lakehouse.process.supervision import Supervisor
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from maintenance.core.config import get_settings
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.table_pass import TableTask, run_table_pass
from maintenance.services.tasks import run_task
from tests import seeding
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase
from tests.vend_answers import vended


BUCKET = "lake"
ROOT = f"s3://{BUCKET}"
#: The table's directory, which the catalog names after its uuid.
LOCATION = "0d9c6f3e-7b2a-4c1e-9f5d-2a8b3c4d5e6f"
URI = f"{ROOT}/{LOCATION}"
WAREHOUSE = "lance_catalog"
TABLE = f"{WAREHOUSE}$db$t"
WAREHOUSE_UUID = "5c4b3a29-1807-4f6e-9d5c-4b3a29180716"
NAMESPACE_UUID = "3f2e1d0c-4b5a-4968-8776-a5b4c3d2e1f0"
#: A second table, with a branch, which is a dataset of its own.
BRANCHED_UUID = "7a1f0e2d-3c4b-4a59-8e6f-b7c8d9e0f1a2"
BRANCHED = f"{ROOT}/{BRANCHED_UUID}"
BRANCH = f"{BRANCHED}/tree/work"
CATALOG = "http://catalog.test"
#: A table that was dropped: the catalog has no row for it.
DROPPED_UUID = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
#: A table that was declared and has no data yet.
DECLARED_UUID = "4d5e6f7a-8b9c-4d0e-a1f2-b3c4d5e6f7a8"


@pytest.fixture(scope="module")
def store_url(moto_url: str) -> str:
    """The shared moto server, holding this module's bucket."""
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=BUCKET)
    return moto_url


@pytest.fixture
def estate(store_url: str, postgres_database: PostgresDatabase) -> Iterator[StorageOptions]:
    """A table of four small fragments in four versions, whose policy keeps two, and a second table with a branch.

    The bucket is emptied afterwards, because what moto holds outlives its server.
    """
    options = lance_storage_options(store_url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
    for uri, versions in ((URI, 4), (BRANCHED, 1)):
        for i in range(versions):
            rows = pa.table({"id": pa.array(range(i * 10, (i + 1) * 10), pa.int64())})
            lance.write_dataset(
                rows, uri, mode="create" if i == 0 else "append", storage_options=options.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True
            )
    lance.dataset(BRANCHED, storage_options=options.in_clear()).create_branch("work")
    namespace = connect("dir", {"root": ROOT, **{f"storage.{key}": value for key, value in options.in_clear().items()}})
    namespace.create_namespace(CreateNamespaceRequest(id=[WAREHOUSE], properties={UUID_PROPERTY: WAREHOUSE_UUID}))
    namespace.create_namespace(CreateNamespaceRequest(id=[WAREHOUSE, "db"], properties={UUID_PROPERTY: NAMESPACE_UUID}))
    namespace.register_table(RegisterTableRequest(id=[WAREHOUSE, "db", "t"], location=LOCATION))
    seeding.put_table(postgres_database.url, LOCATION, name=TABLE, location=URI, laid_out=False)
    namespace.register_table(RegisterTableRequest(id=[WAREHOUSE, "db", "b"], location=BRANCHED_UUID))
    seeding.put_table(postgres_database.url, BRANCHED_UUID, name=f"{WAREHOUSE}$db$b", location=BRANCHED, laid_out=False)
    policy = {"kind": "table", "id": TABLE, "uuid": LOCATION, "compact_enabled": True, "retain_versions": 2, "target_rows_per_fragment": 1000}
    seeding.put_policy(postgres_database.url, policy)
    seeding.put_policy(postgres_database.url, {"kind": "project", "id": "acme", "buckets": [BUCKET], "retain_versions": 1})
    yield options
    s3 = boto3.client("s3", endpoint_url=store_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET):
        for entry in page.get("Contents", []):
            s3.delete_object(Bucket=BUCKET, Key=entry["Key"])


@pytest.fixture
def maintenance(store_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_worker_database: PostgresDatabase) -> Iterator[TestClient]:
    for key, value in {
        "MAINTENANCE_LINEAGE_EMIT_ENABLED": "true",
        "MAINTENANCE_S3_ENDPOINT": store_url,
        "MAINTENANCE_S3_ACCESS_KEY_ID": "test",
        "MAINTENANCE_S3_SECRET_ACCESS_KEY": "test",
        "MAINTENANCE_S3_BUCKET": BUCKET,
        "MAINTENANCE_MIN_VERSIONS_TO_EXPIRE": "1",
        "MAINTENANCE_CATALOG_URL": CATALOG,
    }.items():
        monkeypatch.setenv(key, value)
    from maintenance.core.config import get_settings

    get_settings.cache_clear()
    from maintenance import runtime

    @asynccontextmanager
    async def _started(app: FastAPI) -> AsyncGenerator[None]:
        async with (
            Supervisor() as loops,
            runtime.standing(app, get_settings(), loops) as stands,
            runtime.collaborators(app, get_settings(), loops, secrets=stands.secrets, database=stands.database) as held,
        ):
            app.state.held = held
            yield

    # The worker is no web service. The app is only there to give the test a running loop for the worker's parts.
    with TestClient(FastAPI(lifespan=_started)) as client:
        yield client
    get_settings.cache_clear()


def _vends_for(asked: list[str], options: dict[str, str]) -> respx.MockRouter:
    """Answers as the catalog's credential door and records in `asked` which tables it was asked for."""

    def _vend(request: httpx.Request) -> httpx.Response:
        table = request.url.path.removeprefix("/management/v1/table/").removesuffix("/credentials")
        asked.append(table)
        return httpx.Response(200, json=vended(options, location=URI if table == TABLE else BRANCHED))

    router = respx.mock(base_url=CATALOG, assert_all_called=False)
    router.post(url__regex=r"/management/v1/table/.+/credentials").mock(side_effect=_vend)
    return router


class _RecordingQueue:
    """Records the next pass that a pass schedules."""

    def __init__(self) -> None:
        self.held: list[tuple[Task, datetime]] = []

    async def schedule_at(self, task: Task, at: datetime) -> None:
        self.held.append((task, at))

    async def schedule_first(self, task: Task, at: datetime) -> bool:
        return True


def test_a_tables_task_expires_versions_lists_the_compaction_it_does_not_run_and_holds_its_next(
    estate: StorageOptions, maintenance: TestClient, maintenance_database: Database, postgres_database: PostgresDatabase
) -> None:
    before = lance.dataset(URI, storage_options=estate.in_clear())
    fragments = [fragment.fragment_id for fragment in before.get_fragments()]
    asked: list[str] = []
    queue = _RecordingQueue()
    portal = maintenance.portal
    assert portal is not None, "the client was never entered, so nothing the worker runs with was started"
    task = Task(kind="table", uuid=LOCATION, location=URI)

    with _vends_for(asked, estate.in_clear()):
        portal.call(
            partial(
                run_task,
                task,
                settings=get_settings(),
                queue=cast(TaskQueue, queue),
                emitter=app_of(maintenance).state.held.lineage,
                control=app_of(maintenance).state.held.control,
                database=maintenance_database,
            )
        )

    after = lance.dataset(URI, storage_options=estate.in_clear())
    assert (after.version, [fragment.fragment_id for fragment in after.get_fragments()]) == (before.version, fragments), "the pass rewrote the table"
    assert [version["version"] for version in after.versions()] == [before.version - 1, before.version]
    assert asked == [TABLE], f"the vend door was asked about {asked}"
    record = seeding.read_due(postgres_database.url, LOCATION)
    assert record is not None, f"no due record for {TABLE}"
    assert (record.table, record.uuid, record.location, record.version, record.policy) == (TABLE, LOCATION, URI, before.version, TABLE)
    assert record.compaction is not None and record.compaction.model_dump() == {
        "fragments": 4,
        "candidate_fragments": 4,
        "tasks": 1,
        "target_rows_per_fragment": 1000,
    }
    with psycopg.connect(postgres_database.url) as connection:
        owed = [CloudEvent.model_validate_json(body).data for (body,) in connection.execute("SELECT body FROM rask.events_owed ORDER BY seq").fetchall()]
    named = [dataset_uuids(output) for event in owed for output in event["outputs"] if output["name"] == TABLE]
    assert named == [DatasetUuids(table_uuid=LOCATION, namespace_uuid=NAMESPACE_UUID)], json.dumps(owed)
    assert [held for held, _ in queue.held] == [task], "the pass did not hold the table's next one"


def test_a_compacted_table_leaves_the_due_list_at_a_pass_its_policys_interval_skips(
    estate: StorageOptions, maintenance: TestClient, maintenance_database: Database, postgres_database: PostgresDatabase
) -> None:
    policy = {"kind": "table", "id": TABLE, "uuid": LOCATION, "retain_versions": 2, "compact_interval_hours": 720}
    seeding.put_policy(postgres_database.url, policy)
    task = TableTask(uuid=LOCATION, location=URI)
    with _vends_for([], estate.in_clear()):
        run_table_pass(task, get_settings(), database=maintenance_database)
    assert seeding.read_due(postgres_database.url, LOCATION) is not None, "nothing was due before the compaction"
    lance.dataset(URI, storage_options=estate.in_clear()).optimize.compact_files()

    outcome = run_table_pass(task, get_settings(), database=maintenance_database)

    assert [result.skipped for result in outcome.results] == ["policy_interval"]
    assert seeding.read_due(postgres_database.url, LOCATION) is None


def test_a_branch_is_passed_through_its_tables_row(estate: StorageOptions, maintenance: TestClient, maintenance_database: Database) -> None:
    """A branch has no name of its own in the catalog, so its result carries the table's."""
    with _vends_for([], estate.in_clear()):
        outcome = run_table_pass(TableTask(uuid=BRANCHED_UUID, location=BRANCHED), get_settings(), database=maintenance_database)

    assert [(result.uri, result.table_id, result.refused) for result in outcome.results] == [
        (BRANCHED, "lance_catalog$db$b", None),
        (BRANCH, "lance_catalog$db$b", None),
    ]


def test_a_declared_table_waits_for_its_first_commit_and_asks_no_vend(
    estate: StorageOptions, maintenance: TestClient, maintenance_database: Database, postgres_database: PostgresDatabase
) -> None:
    """There is nothing to maintain yet. The first commit queues a pass, so this one only plans the regular recheck."""
    declared = f"{ROOT}/{DECLARED_UUID}"
    seeding.put_table(postgres_database.url, DECLARED_UUID, name=f"{WAREHOUSE}$db$declared", location=declared)
    asked: list[str] = []
    before = datetime.now(UTC)

    with _vends_for(asked, estate.in_clear()):
        outcome = run_table_pass(TableTask(uuid=DECLARED_UUID, location=declared), get_settings(), database=maintenance_database)

    recheck = timedelta(hours=get_settings().recheck_hours)
    assert (outcome.results, outcome.ended, asked) == ([], None, [])
    assert outcome.next_due is not None and before + recheck <= outcome.next_due <= datetime.now(UTC) + recheck


def test_a_table_no_row_holds_gets_no_pass(estate: StorageOptions, maintenance: TestClient, maintenance_database: Database) -> None:
    outcome = run_table_pass(TableTask(uuid=DROPPED_UUID, location=f"{ROOT}/{DROPPED_UUID}"), get_settings(), database=maintenance_database)

    assert (outcome.ended, outcome.next_due, outcome.results) == ("gone", None, [])
