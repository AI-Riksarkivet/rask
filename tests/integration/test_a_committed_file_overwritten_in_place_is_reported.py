"""Maintenance's pass of a table names every file a commit added that has since been overwritten or deleted.

A vended credential can overwrite a committed file, no session policy can refuse that, and Lance serves a same-size
overwrite without an error. So the catalog records each file a commit adds, and the pass compares the store with it.
"""

import json
import re
import uuid
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import cast
from urllib.parse import quote, unquote

import boto3
import httpx
import lance
import lance_namespace
import pyarrow as pa
import pytest
import respx
from lance import blob_array
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.expiry import DatasetResult
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import Task
from maintenance.services.store_events import StoreEvents
from maintenance.services.table_pass import TableTask
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, MAINTAIN_TIER_DOOR, VENDED, described_by, maintain_tier_door
from tests.live_server import serve
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase
from tests.vend_answers import vended


_TABLE_ID: list[str] = ["lance_catalog", "db", "t"]
_TABLE = "$".join(_TABLE_ID)
_DATA_FILE = r"data/[^/]+\.lance"
_MERGE = "merge_insert?on=id&when_not_matched_insert_all=true"


def _rows(name: str, first: int = 1) -> pa.Table:
    return pa.table({"id": pa.array([first, first + 1], pa.int64()), "name": [name, "amy"]})


class _HoldingQueue:
    """A queue that keeps one follow-up per table, as the real one does."""

    def __init__(self) -> None:
        self.held: list[Task] = []

    async def follow_up(self, task: Task, at: datetime) -> bool:
        if any(held.uuid == task.uuid for held in self.held):
            return False
        self.held.append(task)
        return True


class _Estate:
    """The catalog on a fresh bucket, and maintenance on the same store and database."""

    def __init__(self, url: str, client: httpx.Client, bucket: str, *, database: PostgresDatabase, maintenance: OpenedPool) -> None:
        self.url = url
        self.client = client
        self.bucket = bucket
        self.database = database
        self.maintenance = maintenance.database
        #: Maintenance's pool and the loop it was opened on. A coroutine that awaits the pool must run on that loop.
        self.maintenance_pool = maintenance
        self.stock = lance_namespace.connect("rest", {"uri": str(client.base_url)})
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def create(self, rows: pa.Table) -> str:
        """Create the table and return its location."""
        answer = self._post("create", rows)
        return str(answer.json()["location"])

    def register(self, relative: str) -> str:
        """Register the dataset at `relative` in the bucket as the table and return its location."""
        answer = self.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/register", json={"location": relative})
        assert answer.status_code == 200, answer.text
        return str(answer.json()["location"])

    def write(self, action: str, rows: pa.Table) -> None:
        self._post(action, rows)

    def call(self, action: str, body: dict[str, object]) -> None:
        answer = self.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/{action}", json=body)
        assert answer.status_code == 200, answer.text

    def _post(self, action: str, rows: pa.Table) -> httpx.Response:
        answer = self.client.post(
            f"/v1/table/{quote(_TABLE, safe='$')}/{action}", content=encode_arrow_stream(rows), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}
        )
        assert answer.status_code == 200, answer.text
        return answer

    def key_of(self, location: str) -> str:
        """The store key of the URL `location`."""
        return unquote(location.removeprefix(f"s3://{self.bucket}/").rstrip("/"))

    def keys(self, location: str) -> set[str]:
        """Every object of the table, by its key relative to `location`."""
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=f"{self.key_of(location)}/")
        return {str(item["Key"]).removeprefix(f"{self.key_of(location)}/") for page in pages for item in page.get("Contents", [])}

    def read(self, location: str, relative: str) -> bytes:
        return bytes(self.s3.get_object(Bucket=self.bucket, Key=f"{self.key_of(location)}/{relative}")["Body"].read())

    def put(self, location: str, relative: str, body: bytes) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=f"{self.key_of(location)}/{relative}", Body=body)

    def delete(self, location: str, relative: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=f"{self.key_of(location)}/{relative}")

    def table_uuid(self) -> str:
        return str(self.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/describe", json={}).json()["properties"][UUID_PROPERTY])

    def recorded(self) -> list[str]:
        """The transactions whose added files are still recorded."""
        return seeding.committed_file_transactions(self.database.url, self.table_uuid())

    def settings(self, **extra: object) -> MaintenanceSettings:
        return MaintenanceSettings.model_validate(
            {
                "s3_endpoint": self.url,
                "s3_access_key_id": "test",
                "s3_secret_access_key": "test",
                "s3_bucket": self.bucket,
                "control_root": f"s3://{self.bucket}",
                "catalog_url": CATALOG_URL,
                **extra,
            }
        )

    def passed(self, location: str, *, reclaiming: bool = False, door: AbstractContextManager[respx.MockRouter] | None = None) -> DatasetResult:
        """Run maintenance's pass of the table at `location` and return its result for the table's own dataset.

        `reclaiming` sets a policy that keeps only the latest version. `door` replaces the maintain-tier door.
        """
        table_uuid = self.table_uuid()
        if reclaiming:
            seeding.put_policy(self.database.url, {"kind": "table", "id": _TABLE, "uuid": table_uuid, "retain_versions": 1})
        settings = self.settings(**({"min_versions_to_expire": 1} if reclaiming else {}))
        with door or maintain_tier_door(described_by(self.client)):
            outcome = table_pass.run_table_pass(TableTask(uuid=table_uuid, location=location), settings, database=self.maintenance)
        assert outcome.ended is None and outcome.results, outcome
        result = outcome.results[0]
        assert result.error is None, result.error
        return result

    def reported_from(self, events: Sequence[bytes]) -> dict[str, tuple[str | None, list[str]]]:
        """Handle the store's `events`, run the pass of each table they queued, and return by table uuid what cut the pass
        short and the files it named."""
        queue = _HoldingQueue()
        handler = StoreEvents(self.settings(), cast(TaskQueue, queue), database=self.maintenance)
        for event in events:
            self.maintenance_pool.loop.call(handler.hold_passes, event)
        results = {task.uuid: self.passed(task.location) for task in queue.held}
        return {table: (result.skipped, result.overwritten_files) for table, result in results.items()}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, postgres_database: PostgresDatabase, opened_maintenance_pool: OpenedPool) -> Iterator[_Estate]:
    bucket = f"overwritten-{uuid.uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=bucket)
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_TRASH_GRACE_DAYS": "1",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with serve(app) as url, httpx.Client(base_url=url, timeout=120) as client:
        yield _Estate(moto_url, client, bucket, database=postgres_database, maintenance=opened_maintenance_pool)
    get_settings.cache_clear()


def _added_by(estate: _Estate, location: str, commit: Callable[[], None], pattern: str) -> str:
    """The first file `commit` added that matches `pattern`, relative to the table."""
    before = estate.keys(location)
    commit()
    added = sorted(key for key in estate.keys(location) - before if re.fullmatch(pattern, key))
    assert added, f"precondition: the commit added a file matching {pattern}: {sorted(estate.keys(location) - before)}"
    return added[0]


def _stock_append(estate: _Estate, location: str) -> None:
    """A stock client's append, committed through `version/create`."""
    written = lance.fragment.write_fragments(_rows("bob", 3), location, storage_options=estate.key.in_clear())
    lance.LanceDataset.commit(
        location,
        lance.LanceOperation.Append(written),
        read_version=lance.dataset(location, storage_options=estate.key.in_clear()).version,
        storage_options=estate.key.in_clear(),
        namespace_client=estate.stock,
        table_id=_TABLE_ID,
        namespace_client_managed_versioning=True,
    )


def _the_create_doors_write(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, next(key for key in sorted(estate.keys(location)) if re.fullmatch(_DATA_FILE, key))


def _an_insert_into_a_table_registered_under_a_prefix_named_data(estate: _Estate) -> tuple[str, str]:
    """A registered table whose prefix has a segment named `data`, like Lance's own directory, and one holding a `%`,
    which its location spells escaped."""
    key = "x 100%/data/t"
    written = f"s3://{estate.bucket}/{quote(key)}"
    lance.write_dataset(_rows("bob"), written, storage_options=estate.key.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True)
    location = estate.register(key)
    assert "data" in estate.key_of(location).split("/")[1:-1], f"precondition: a segment before the table's own is named data: {location}"
    return location, _added_by(estate, location, lambda: estate.write("insert", _rows("eve", 3)), _DATA_FILE)


def _a_blob_sidecar_of_the_create_doors_write(estate: _Estate) -> tuple[str, str]:
    location = estate.create(pa.table({"id": pa.array([1], pa.int64()), "payload": blob_array([b"p" * 200_000])}))
    return location, next(key for key in sorted(estate.keys(location)) if re.fullmatch(r"data/[^/]+/[^/]+\.blob", key))


def _the_create_doors_overwrite(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: estate.write("create?mode=Overwrite", _rows("eve")), _DATA_FILE)


def _the_insert_doors_append(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: estate.write("insert", _rows("eve", 3)), _DATA_FILE)


def _the_insert_doors_append_naming_main(estate: _Estate) -> tuple[str, str]:
    """An append naming `main`, which Lance records as the unnamed ref."""
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: estate.write("insert?branch=main", _rows("eve", 3)), _DATA_FILE)


def _a_doors_stamped_merge(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: estate.write(_MERGE, _rows("eve", 3)), _DATA_FILE)


def _a_deletion_file_of_a_doors_stamped_delete(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: estate.call("delete", {"predicate": "id = 1"}), r"_deletions/[^/]+")


def _a_branch_data_file_of_a_doors_stamped_merge(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    estate.call("branches/create", {"name": "b"})
    return location, _added_by(estate, location, lambda: estate.write(f"{_MERGE}&branch=b", _rows("eve", 3)), r"tree/b/data/[^/]+\.lance")


def _a_stock_clients_version_create(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: _stock_append(estate, location), _DATA_FILE)


def _the_transaction_file_of_a_stock_clients_version_create(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    return location, _added_by(estate, location, lambda: _stock_append(estate, location), r"_transactions/[^/]+\.txn")


def _an_index_file_of_a_stock_clients_version_create(estate: _Estate) -> tuple[str, str]:
    location = estate.create(_rows("bob"))
    opened = lance.dataset(namespace_client=estate.stock, table_id=_TABLE_ID, storage_options=estate.key.in_clear())
    return location, _added_by(estate, location, lambda: opened.create_scalar_index("id", "BTREE"), r"_indices/[^/]+/[^/]+")


def _overwritten(estate: _Estate, location: str, relative: str) -> None:
    """Replace the file by other bytes of the same size, as a holder of the table's write vend can."""
    held = estate.read(location, relative)
    estate.put(location, relative, bytes([held[0] ^ 0xFF]) + held[1:])


def _deleted(estate: _Estate, location: str, relative: str) -> None:
    """Delete the file while a retained version names it, as a holder of the table's maintain vend can."""
    estate.delete(location, relative)


def _deleted_then_put_back(estate: _Estate, location: str, relative: str) -> None:
    """Delete every file the commit added, run a pass, then put them back with `relative` replaced.

    A pass that forgot the records while the files were gone would report nothing now.
    """
    added = {key: estate.read(location, key) for key in estate.keys(location) if key == relative or re.fullmatch(r"_transactions/[^/]+\.txn", key)}
    for key in added:
        estate.delete(location, key)
    estate.passed(location)
    for key, held in added.items():
        estate.put(location, key, bytes([held[0] ^ 0xFF]) + held[1:] if key == relative else held)


def _deleted_while_its_branch_is_hidden(estate: _Estate, location: str, relative: str) -> None:
    """Hide branch `b`, delete the files its commit added, run a pass, then restore all of them but `relative`.

    While the branch is hidden no ref the pass can list names the files, and it must keep their records.
    """
    estate.call("branches/delete", {"name": "b"})
    transactions = {key: estate.read(location, key) for key in estate.keys(location) if re.fullmatch(r"tree/b/_transactions/[^/]+\.txn", key)}
    for key in (relative, *transactions):
        estate.delete(location, key)
    estate.passed(location)
    for key, held in transactions.items():
        estate.put(location, key, held)
    restored = estate.client.post(f"/management/v1/table/{quote(_TABLE, safe='$')}/branches/restore", json={"name": "b"})
    assert restored.status_code == 200, restored.text


@pytest.mark.parametrize(
    ("commit", "tamper"),
    [
        pytest.param(_a_blob_sidecar_of_the_create_doors_write, _overwritten, id="a-blob-sidecar"),
        pytest.param(_the_create_doors_overwrite, _overwritten, id="the-create-doors-overwrite"),
        pytest.param(_the_insert_doors_append, _overwritten, id="the-insert-doors-append"),
        pytest.param(_the_insert_doors_append_naming_main, _overwritten, id="the-insert-doors-append-naming-main"),
        pytest.param(_a_doors_stamped_merge, _overwritten, id="a-doors-stamped-merge"),
        pytest.param(_a_deletion_file_of_a_doors_stamped_delete, _overwritten, id="a-deletion-file"),
        pytest.param(_a_branch_data_file_of_a_doors_stamped_merge, _overwritten, id="a-branch-data-file"),
        pytest.param(_a_stock_clients_version_create, _overwritten, id="a-stock-clients-version-create"),
        pytest.param(_the_transaction_file_of_a_stock_clients_version_create, _overwritten, id="a-transaction-file"),
        pytest.param(_an_index_file_of_a_stock_clients_version_create, _overwritten, id="an-index-file"),
        pytest.param(_the_create_doors_write, _deleted, id="deleted"),
        pytest.param(_the_create_doors_write, _deleted_then_put_back, id="deleted-then-put-back"),
        pytest.param(_a_branch_data_file_of_a_doors_stamped_merge, _deleted_while_its_branch_is_hidden, id="deleted-while-its-branch-is-hidden"),
    ],
)
def test_a_file_a_commit_added_is_named_by_its_tables_pass_once_it_is_not_as_committed(
    estate: _Estate, commit: Callable[[_Estate], tuple[str, str]], tamper: Callable[[_Estate, str, str], None]
) -> None:
    location, relative = commit(estate)
    tamper(estate, location, relative)

    assert estate.passed(location).overwritten_files == [relative]


def _store_event(bucket: str, key: str) -> bytes:
    """The event RustFS 1.0.3 publishes for a write of `key`: one record, with the key URL-encoded."""
    name, encoded = "s3:ObjectCreated:Put", quote(key, safe="")
    record = {
        "bucket_name": bucket,
        "object_name": encoded,
        "event_name": name,
        "data": {"eventVersion": "2.1", "eventSource": "rustfs:s3", "eventName": name, "s3": {"bucket": {"name": bucket}, "object": {"key": encoded}}},
    }
    return json.dumps({"EventName": name, "Key": f"{bucket}/{key}", "Records": [record]}).encode()


def _no_policy(estate: _Estate, location: str) -> None:
    return None


def _a_cadence_that_skips_the_pass(estate: _Estate, location: str) -> None:
    """A policy under which the table was maintained a minute ago, so its next pass stops early."""
    policy: dict[str, object] = {"kind": "table", "id": _TABLE, "uuid": estate.table_uuid(), "compact_enabled": True, "compact_interval_hours": 24}
    seeding.put_policy(estate.database.url, policy)
    stamped = datetime.now(UTC) - timedelta(minutes=1)
    seeding.put_cadence_stamp(estate.database.url, policy, table_uuid=estate.table_uuid(), uri=location, at=stamped)


@pytest.mark.parametrize(
    ("commit", "arrange", "cut_short_by"),
    [
        pytest.param(_the_create_doors_write, _no_policy, None, id="a-table-with-no-policy"),
        pytest.param(_the_create_doors_write, _a_cadence_that_skips_the_pass, "policy_interval", id="a-pass-its-policys-cadence-skips"),
        pytest.param(_an_insert_into_a_table_registered_under_a_prefix_named_data, _no_policy, None, id="a-table-registered-under-a-prefix-named-data"),
    ],
)
def test_an_overwrite_is_reported_by_the_pass_its_store_event_holds(
    estate: _Estate,
    commit: Callable[[_Estate], tuple[str, str]],
    arrange: Callable[[_Estate, str], None],
    cut_short_by: str | None,
) -> None:
    location, relative = commit(estate)
    arrange(estate, location)
    _overwritten(estate, location, relative)
    events = [
        _store_event(estate.bucket, key) for key in (f"{estate.key_of(location)}/{relative}", "_file_identities/a/b.json", f"{uuid.uuid4()}/data/x.lance")
    ]

    reported = estate.reported_from(events)

    assert reported == {estate.table_uuid(): (cut_short_by, [relative])}


def _vended(location: str) -> httpx.Response:
    return httpx.Response(200, json=vended(VENDED, location=location))


@contextmanager
def _maintain_door_answering(answer: httpx.Response) -> Generator[respx.MockRouter]:
    """The maintain-tier door, giving `answer` to every request."""
    with respx.mock() as router:
        router.post(url__regex=MAINTAIN_TIER_DOOR, params={"tier": "maintain"}).mock(return_value=answer)
        yield router


def test_a_record_is_forgotten_once_no_retained_version_names_its_files(estate: _Estate) -> None:
    location = estate.create(_rows("bob"))
    estate.write("create?mode=Overwrite", _rows("eve"))
    table = lance.dataset(location, storage_options=estate.key.in_clear())
    overwrite = table.read_transaction(2)
    assert overwrite is not None, "precondition: each version names its transaction"

    passed = estate.passed(location, reclaiming=True, door=_maintain_door_answering(_vended(location)))

    assert (passed.overwritten_files, passed.refused_by, estate.recorded()) == ([], None, [overwrite.uuid])
