"""A table may keep its data files in a second bucket, a data base, and those files are reclaimed with the rest of it.

Lance's own cleanup leaves them. On pylance 13.0.0 `cleanup_old_versions` deletes nothing outside the table's root,
although `lance_docs/lance/guide/read_and_write.md` says it does, so maintenance deletes them itself.
"""

import asyncio
import logging
import uuid
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from urllib.parse import quote

import boto3
import lance
import psycopg
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from lance_namespace import ConcurrentModificationError, ErrorCode, InvalidInputError, LanceNamespace
from pydantic import SecretStr

from catalog.api import commit_reconcile, events_relay, owed_steps, security
from catalog.api.dependencies import get_control_emitter
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import get_settings
from catalog.services import commit_attempts
from catalog.services.request_lease import LEASE
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import base_registry, data_directories
from lakehouse.records.base_registry import BaseOrigin, BaseRole, RecordedBase
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.errors import StoreUnansweredError
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import FILE_AUDIT_LOGGER
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.due import TableIds
from maintenance.services.expiry import DatasetResult
from maintenance.services.naming import policy_owners
from maintenance.services.plan import PlanContext
from maintenance.services.purge import purge_expired_trash
from maintenance.services.reconcile import CATEGORIES, ReconcileReport
from tests import seeding
from tests.app_state import app_of
from tests.callers import person
from tests.control_emitter_double import ControlEmitterDouble
from tests.exported_points import Exported
from tests.integration import residue_task
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors, described_by, maintain_tier_door
from tests.integration.stock_commits import commit_first_version
from tests.postgres_server import PostgresDatabase


def _deleted(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Returns the path of each object that a delete was logged for."""
    return [
        str(getattr(record, "file_audit.path"))
        for record in caplog.records
        if record.name == FILE_AUDIT_LOGGER and getattr(record, "file_audit.mode", None) == "delete"
    ]


def _ids(start: int, stop: int) -> pa.Table:
    return pa.table({"id": pa.array(range(start, stop), pa.int64())})


class _Estate:
    """A catalog on one bucket, with a second bucket approved as a data base."""

    def __init__(self, url: str, client: TestClient, bucket: str, second: str, database: Database) -> None:
        self.database = database
        self.url = url
        self.client = client
        self.overrides = app_of(client).dependency_overrides
        self.bucket = bucket
        self.second = second
        self.root = f"s3://{bucket}"
        self.data_base = f"s3://{second}/data"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def creating(self, table: str, rows: pa.Table, *, mode: str | None = None, based: bool = True, key: str | None = None) -> Response:
        """The answer to a create of `table`, with its data files on the data base if `based`, under the idempotency `key`."""
        params = {**({"data_base": self.data_base} if based else {}), **({"mode": mode} if mode else {})}
        headers = {"Content-Type": ARROW_STREAM_MEDIA_TYPE, **({"Idempotency-Key": key} if key else {})}
        return self.client.post(f"/v1/table/{quote(table, safe='$')}/create", params=params, content=encode_arrow_stream(rows), headers=headers)

    def create(self, table: str, rows: pa.Table, *, mode: str | None = None) -> str:
        """Creates `table` with its data files on the data base, and returns its location."""
        answer = self.creating(table, rows, mode=mode)
        assert answer.status_code == 200, answer.text
        return str(answer.json()["location"])

    def door(self, table: str, action: str, **body: object) -> None:
        answer = self.client.post(f"/v1/table/{quote(table, safe='$')}/{action}", json=body)
        assert answer.status_code == 200, f"{action} {table!r}: {answer.text}"

    def directory(self, location: str) -> str:
        """Returns the directory the table was given on the data base, as its base record names it."""
        record = base_registry.read_base_record(self.database, location)
        assert record is not None, "precondition: the create recorded the table's bases"
        directories = [entry.path for entry in record.entries if entry.role is base_registry.BaseRole.DATA]
        assert len(directories) == 1, f"precondition: one data directory, under the approved base: {record}"
        return directories[0]

    def keys(self, bucket: str, prefix: str) -> dict[str, int]:
        """Returns the size of each object under `prefix`, by key."""
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        return {str(entry["Key"]): int(entry["Size"]) for page in pages for entry in page.get("Contents", [])}

    def files(self, directory: str) -> dict[str, int]:
        """Returns the size of each file in a data directory, by its name there."""
        bucket, _, prefix = directory.partition("/")
        return {key.removeprefix(f"{prefix}/"): size for key, size in self.keys(bucket, f"{prefix}/").items()}

    def maintenance(self, **extra: object) -> MaintenanceSettings:
        return MaintenanceSettings.model_validate(
            {
                "s3_endpoint": self.url,
                "s3_access_key_id": "test",
                "s3_secret_access_key": "test",
                "s3_bucket": self.bucket,
                "control_root": self.root,
                **extra,
            }
        )

    def maintained(self, table: str, location: str, *, now: datetime) -> DatasetResult:
        """Runs a maintenance pass at the time `now`, with every version but the current one reclaimable."""
        described = {name: self.client.post(f"/v1/namespace/{name}/describe", json={}) for name in ("lance_catalog", "lance_catalog$db")}
        assert [answer.status_code for answer in described.values()] == [200, 200], [answer.text for answer in described.values()]
        settings = self.maintenance(min_versions_to_expire=1, catalog_url=CATALOG_URL)
        ids = TableIds(
            by_location={normalise(location): table},
            namespace_uuids={name: str(answer.json()["properties"][UUID_PROPERTY]) for name, answer in described.items()},
        )
        readings = table_pass.PassReadings(
            table_ids=ids,
            context=PlanContext(policy=None, now=now, older_than=timedelta(0)),
            table=table,
            owners=policy_owners(ids, table, database=self.database),
            database=self.database,
        )
        with maintain_tier_door(described_by(self.client)):
            return table_pass.maintain_dataset(location, readings=readings, settings=settings)


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database) -> Iterator[_Estate]:
    suffix = uuid.uuid4().hex[:10]
    bucket, second = f"tables-{suffix}", f"base-{suffix}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for name in (bucket, second):
        s3.create_bucket(Bucket=name)
    for name, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_MULTIBASE_DATA_BASES": f"s3://{second}/data",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_TRASH_GRACE_DAYS": "1",
    }.items():
        monkeypatch.setenv(name, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield _Estate(moto_url, client, bucket, second, maintenance_database)
    app.dependency_overrides.clear()
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("days", "superseded_kept"),
    [pytest.param(0, True, id="a-file-younger-than-the-age-is-kept"), pytest.param(8, False, id="a-file-past-the-age-is-reclaimed")],
)
def test_the_expiry_pass_reclaims_a_base_file_nothing_references(estate: _Estate, days: int, superseded_kept: bool, caplog: pytest.LogCaptureFixture) -> None:
    """A file no version names may belong to a write still under way, so it is kept for 7 days, as Lance's cleanup does.

    A branch still reads the first file, and the last one holds a deleted row that only a compaction can drop.
    """
    table = f"lance_catalog$db$t{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ids(0, 3))
    directory = estate.directory(location)
    branched = estate.files(directory)
    estate.door(table, "branches/create", name="keep")
    estate.create(table, _ids(3, 6), mode="overwrite")
    superseded = {name: size for name, size in estate.files(directory).items() if name not in branched}
    estate.create(table, _ids(6, 9), mode="overwrite")
    current = {name: size for name, size in estate.files(directory).items() if name not in branched and name not in superseded}
    estate.door(table, "delete", predicate="id = 6")
    assert len(branched) == len(superseded) == len(current) == 1, f"precondition: one base file per write: {estate.files(directory)}"
    transactions = f"{location.removeprefix(f'{estate.root}/')}/_transactions/"
    held = set(estate.keys(estate.bucket, transactions))
    caplog.set_level(logging.INFO, logger=FILE_AUDIT_LOGGER)

    result = estate.maintained(table, location, now=datetime.now(UTC) + timedelta(days=days))

    assert (result.error, result.refused) == (None, None), result
    assert estate.files(directory) == {**branched, **current, **(superseded if superseded_kept else {})}
    assert (result.base_files_removed, result.base_bytes_removed) == ((0, 0) if superseded_kept else (1, sum(superseded.values())))
    assert result.base_fragments_holding_deleted_rows == 1
    # Lance logs nothing about the transaction files its cleanup removes, so the pass must.
    removed = sorted(f"{estate.bucket}/{key}" for key in held - set(estate.keys(estate.bucket, transactions)))
    assert removed, "precondition: the pass reclaimed versions, and with them their transaction files"
    assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a transaction file the pass removed has no delete line"


def test_the_expiry_pass_keeps_the_base_files_of_a_branch_a_recoverable_delete_hides(estate: _Estate) -> None:
    """Lance does not list a deleted branch, but restoring it needs every file it wrote."""
    name = f"r{uuid.uuid4().hex[:8]}"
    table, location = f"lance_catalog$db${name}", f"{estate.root}/{name}"
    options = estate.key.in_clear()
    main = lance.write_dataset(
        _ids(0, 3),
        location,
        storage_options=options,
        data_storage_version="2.2",
        enable_stable_row_ids=True,
        initial_bases=[lance.DatasetBasePath(f"{estate.data_base}/{name}", is_dataset_root=False, name="data")],
        target_bases=["data"],
    )
    lance.write_dataset(_ids(10, 13), main.create_branch("work"), mode="append", target_bases=["data"], storage_options=options)
    estate.door(table, "register", location=name)
    estate.door(table, "branches/delete", name="work")

    result = estate.maintained(table, location, now=datetime.now(UTC) + timedelta(days=8))

    restored = estate.client.post(f"/management/v1/table/{quote(table, safe='$')}/branches/restore", json={"name": "work"})
    assert (result.error, result.base_files_removed, restored.status_code) == (None, 0, 200), restored.text
    work = lance.dataset(location, storage_options=options).checkout_version(("work", None))
    assert sorted(work.to_table()["id"].to_pylist()) == [0, 1, 2, 10, 11, 12]


def _clean_report() -> ReconcileReport:
    return ReconcileReport(
        checked_at=datetime.now(UTC).isoformat(),
        counts=dict.fromkeys(CATEGORIES, 0),
        total=0,
    )


def _expired(database_url: str, table: str) -> str:
    """Makes the drop of `table` one that is past its deadline and released, and returns the table's uuid."""
    (dropped,) = [str(row["object_uuid"]) for row in seeding.trashed(database_url) if row["dropped_as"] == table]
    past = datetime.now(UTC) - timedelta(days=1)
    seeding.put_trash(database_url, dropped, name=table, dropped_at=past - timedelta(days=7), deadline=past, released_at=datetime.now(UTC))
    return dropped


def test_the_purge_deletes_a_trashed_tables_data_directory_with_its_root(
    estate: _Estate, maintenance_database: Database, catalog_database: PostgresDatabase, caplog: pytest.LogCaptureFixture
) -> None:
    table = f"lance_catalog$db$p{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ids(0, 3))
    estate.create(table, _ids(3, 6), mode="overwrite")
    directory = estate.directory(location)
    root_prefix = f"{location.removeprefix(f'{estate.root}/')}/"
    estate.door(table, "drop")
    held = {**estate.keys(estate.bucket, root_prefix), **estate.files(directory)}
    assert len(estate.files(directory)) == 2, "precondition: the create and the overwrite each left a file on the base"
    _expired(catalog_database.url, table)
    markers = {key for key in estate.keys(estate.bucket, "") if key.endswith("/")}
    removed = sorted(
        [*(f"{estate.bucket}/{key}" for key in estate.keys(estate.bucket, root_prefix)), *(f"{directory}/{name}" for name in estate.files(directory))]
    )
    caplog.set_level(logging.INFO, logger=FILE_AUDIT_LOGGER)

    with catalog_doors(estate.client):
        out = asyncio.run(
            purge_expired_trash(
                estate.maintenance(trash_purge_enabled=True, catalog_url=CATALOG_URL),
                database=maintenance_database,
                report=_clean_report(),
                control=ControlEmitterDouble(),
                data_roots={estate.root},
            )
        )

    assert out.refused == [], out.refused
    assert [(purged.id, purged.files_deleted, purged.bytes_deleted) for purged in out.purged] == [(table, len(held), sum(held.values()))]
    assert (estate.keys(estate.bucket, root_prefix), estate.files(directory)) == ({}, {}), "the purge left bytes of the table it reclaimed"
    assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a file the purge removed has no delete line of its own"
    # The purge's credential may not write a directory marker. moto does not check that, AWS does.
    assert {key for key in estate.keys(estate.bucket, "") if key.endswith("/")} <= markers, "the purge wrote a directory marker"
    assert base_registry.read_base_record(estate.database, location) is None, "the base record outlived the bytes it named"
    assert seeding.data_directory_holder(catalog_database.url, directory) is None


def test_the_purge_leaves_a_directory_no_row_holds_for_its_table_and_still_purges_the_table(
    estate: _Estate, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    table = f"lance_catalog$db$q{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ids(0, 3))
    root_prefix = f"{location.removeprefix(f'{estate.root}/')}/"
    # The table's record names the whole data base, which other tables keep their files on too.
    seeding.end_base_record(catalog_database.url, location)
    seeding.put_base_record(catalog_database.url, location, [RecordedBase(path=estate.data_base, role=BaseRole.DATA, origin=BaseOrigin.CREATE)])
    estate.door(table, "drop")
    on_the_base = estate.keys(estate.second, "data/")
    _expired(catalog_database.url, table)

    with catalog_doors(estate.client):
        out = asyncio.run(
            purge_expired_trash(
                estate.maintenance(trash_purge_enabled=True, catalog_url=CATALOG_URL),
                database=maintenance_database,
                report=_clean_report(),
                control=ControlEmitterDouble(),
                data_roots={estate.root},
            )
        )

    assert (out.refused, [purged.id for purged in out.purged]) == ([], [table]), out
    assert (estate.keys(estate.bucket, root_prefix), estate.keys(estate.second, "data/")) == ({}, on_the_base), "the purge reached the shared base"
    assert base_registry.read_base_record(estate.database, location) is None


@contextmanager
def _writes_after(then: Callable[[pytest.MonkeyPatch, str], None]) -> Generator[None]:
    """Runs `then` with the table's key once each version is made final, before Lance is told."""
    call = native.call
    with pytest.MonkeyPatch.context() as patched:

        def _lands(ns: LanceNamespace, method: str, *args: Any) -> object:  # noqa: ANN401 — the call's own arguments
            answer = call(ns, method, *args)
            if method == "create_table_version":
                then(patched, dict(args[0])["manifest_path"].split("/_versions/")[0])
            return answer

        patched.setattr(native, "call", _lands)
        yield


def _raising(told: Exception) -> Callable[[pytest.MonkeyPatch, str], None]:
    def _tell(_patched: pytest.MonkeyPatch, _key: str) -> None:
        raise told

    return _tell


def _uuid_of(estate: _Estate, table: str) -> str:
    return str(estate.client.post(f"/v1/table/{quote(table, safe='$')}/describe", json={}).json()["properties"][UUID_PROPERTY])


def _relayed(estate: _Estate, database_url: str) -> None:
    """Has the relay judge every event a door filed and never settled, as if its request had ended long ago."""
    with psycopg.connect(database_url, autocommit=True) as superuser:
        superuser.execute("UPDATE rask.events_owed SET owed_at = owed_at - %s WHERE state = 'intended'", (2 * LEASE,))
    assert estate.client.portal is not None
    estate.client.portal.call(events_relay.tick, Tick(app_of(estate.client), get_settings()))


def _checked(estate: _Estate) -> commit_reconcile.CommitReconcileTick:
    """Runs the commit check over every table, as a catalog that signs its callers in, on commits of any age."""
    signed_in = {"oidc_enabled": True, "oidc_issuer": "https://issuer.test", "oidc_audience": "lance-catalog", "oidc_idp_id": "dex"}
    # The store stamps whole seconds, so a grace of zero would leave out a version written this second.
    settings = get_settings().model_copy(update={**signed_in, "commit_reconcile_grace_seconds": -1})
    assert estate.client.portal is not None
    return estate.client.portal.call(commit_reconcile.walk, Tick(app_of(estate.client), settings))


def _dropped_whole(estate: _Estate, database_url: str, table: str) -> dict[str, int]:
    """Drops `table`, reclaims it, and returns what that leaves on the second bucket."""
    table_uuid = _uuid_of(estate, table)
    # No table's bytes go before its events are sent.
    _relayed(estate, database_url)
    assert estate.client.post(f"/v1/table/{quote(table, safe='$')}/drop", params={"purge": "true"}, json={}).status_code == 200
    residue_task.reclaim(estate.client, estate.database, database_url, table_uuid, residue_task.settings_on(estate.url, estate.bucket))
    return estate.keys(estate.second, "")


@pytest.mark.parametrize("declared", [pytest.param(True, id="a-declared-name"), pytest.param(False, id="an-undeclared-name")])
@pytest.mark.parametrize(
    "told",
    [
        pytest.param(StoreUnansweredError("the store did not answer the write", response={}), id="its-answer-was-lost"),
        # The backend's words when a retried put meets the manifest its first try wrote.
        pytest.param(ConcurrentModificationError("Version 1 already exists"), id="its-retry-met-its-own-manifest"),
    ],
)
def test_a_create_whose_commit_landed_is_answered_as_a_success(estate: _Estate, catalog_database: PostgresDatabase, told: Exception, declared: bool) -> None:
    """It records the files and the author, and tells of the create once, as a write whose answer arrived does."""
    control = ControlEmitterDouble()
    estate.overrides[security.authenticate] = lambda: person("alice")
    estate.overrides[get_control_emitter] = lambda: control
    table = f"lance_catalog$db$l{uuid.uuid4().hex[:8]}"
    if declared:
        estate.door(table, "declare")

    with _writes_after(_raising(told)):
        answer = estate.creating(table, _ids(0, 3))

    assert (answer.status_code, answer.json().get("version")) == (200, 1), answer.text
    assert estate.client.post(f"/v1/table/{quote(table, safe='$')}/count_rows", json={}).text == "3"
    table_uuid = _uuid_of(estate, table)
    with psycopg.connect(catalog_database.url) as superuser:
        files = superuser.execute("SELECT count(*) FROM rask.committed_files WHERE table_uuid = %s", (table_uuid,)).fetchone()
        authors = superuser.execute("SELECT version, author FROM rask.commit_authors WHERE table_uuid = %s", (table_uuid,)).fetchall()
        untold = superuser.execute("SELECT count(*) FROM rask.events_owed WHERE state = 'intended'").fetchone()
    assert (files, authors) == ((1,), [(1, "dex~alice")])
    created = [event.object_name for event in control.events if event.action == "table_created"]
    assert (created, untold) == ([table], (0,)), "the create is told once, and no event is left for the relay to tell"
    assert _dropped_whole(estate, catalog_database.url, table) == {}


@pytest.mark.parametrize(
    "told",
    [
        pytest.param(StoreUnansweredError("the store did not answer the write", response={}), id="its-answer-was-lost"),
        # The backend's words when the store landed the put, lost the answer, and calls the retried upload unknown.
        pytest.param(InvalidInputError("Staging manifest not found"), id="its-retry-was-refused"),
    ],
)
def test_a_create_whose_version_cannot_be_read_keeps_a_readable_table(
    estate: _Estate, catalog_database: PostgresDatabase, caplog: pytest.LogCaptureFixture, told: Exception
) -> None:
    """It is answered as unknown, whatever the put raised, and what it did is told and answered later.

    The table was declared before, so it stays. Its version may name the directory, so the table keeps that too.
    """
    control = ControlEmitterDouble()
    estate.overrides[security.authenticate] = lambda: person("alice")
    estate.overrides[get_control_emitter] = lambda: control
    table, key = f"lance_catalog$db$u{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    estate.door(table, "declare")

    def _lost_with_every_read(patched: pytest.MonkeyPatch, _key: str) -> None:
        call = native.call

        def _unanswered(ns: LanceNamespace, method: str, *args: object) -> object:
            if method == "describe_table_version":
                raise OSError("the store did not answer the read")
            return call(ns, method, *args)

        patched.setattr(native, "call", _unanswered)
        raise told

    with _writes_after(_lost_with_every_read):
        failed = estate.creating(table, _ids(0, 3), key=key)

    counted = estate.client.post(f"/v1/table/{quote(table, safe='$')}/count_rows", json={})
    answered = (failed.status_code, failed.json().get("title"), counted.status_code, counted.text)
    assert answered == (500, "CommitOutcomeUnknownError", 200, "3"), failed.text
    assert [record.levelno for record in caplog.records if record.getMessage() == "committed_files_unrecorded"] == [logging.ERROR]
    checked = _checked(estate)
    assert (checked.tables, checked.unauthored, checked.unreadable) == (1, 0, 0), checked
    _relayed(estate, catalog_database.url)
    resent = estate.creating(table, _ids(0, 3), key=key)
    assert (resent.status_code, resent.json().get("version")) == (200, 1), resent.text
    with psycopg.connect(catalog_database.url) as superuser:
        # This catalog has no bus, so an event the relay would publish stays owed.
        relayed = superuser.execute("SELECT state, body::json->>'actor' FROM rask.events_owed WHERE body::json->>'action' = 'table_created'").fetchall()
    sent = [event.object_name for event in control.events if event.action == "table_created"]
    assert (relayed, sent) == ([("owed", "user:dex~alice")], []), "the create is told once, by the relay"
    assert _dropped_whole(estate, catalog_database.url, table) == {}, "the drop left the create's data file on the base"


def _while_it_uploads(racing: pytest.MonkeyPatch, rival: Callable[[], None]) -> None:
    """Runs `rival` before the last row of the next write."""
    write = lance.write_dataset

    def _overtaken(rows: pa.Table, *args: Any, **options: Any) -> lance.LanceDataset:  # noqa: ANN401 — the write's own arguments
        racing.setattr(lance, "write_dataset", write)

        def _batches() -> Iterator[pa.RecordBatch]:
            *early, last = rows.to_batches(max_chunksize=1)
            yield from early
            rival()
            yield last

        return write(pa.RecordBatchReader.from_batches(rows.schema, _batches()), *args, **options)

    racing.setattr(lance, "write_dataset", _overtaken)


def _right_before_its_put(racing: pytest.MonkeyPatch, rival: Callable[[], None]) -> None:
    """Runs `rival` when the next version is about to be made final, after Lance's last look at the table."""
    call = native.call

    def _overtaken(ns: LanceNamespace, method: str, *args: object) -> object:
        if method == "create_table_version":
            racing.setattr(native, "call", call)
            rival()
        return call(ns, method, *args)

    racing.setattr(native, "call", _overtaken)


@pytest.mark.parametrize(
    ("based", "beaten_by", "lands"),
    [
        pytest.param(False, "a-create", _while_it_uploads, id="by-a-create"),
        pytest.param(False, "a-create", _right_before_its_put, id="by-a-create-right-before-its-put"),
        pytest.param(True, "a-create", _while_it_uploads, id="by-a-create-on-a-data-base"),
        pytest.param(False, "a-stock-client", _while_it_uploads, id="by-a-stock-clients-commit"),
    ],
)
def test_the_create_that_loses_a_declared_table_leaves_the_winner_whole(
    estate: _Estate, catalog_database: PostgresDatabase, based: bool, beaten_by: str, lands: Callable[[pytest.MonkeyPatch, Callable[[], None]], None]
) -> None:
    """The loser's file on a data base stays until the table ends.

    The winner's manifest does not declare the loser's directory, and the pass's credential covers only what the manifest
    declares.
    """
    estate.overrides[security.authenticate] = lambda: person("alice")
    table = f"lance_catalog$db$r{uuid.uuid4().hex[:8]}"
    estate.door(table, "declare")
    won: list[Response] = []
    exported = Exported()

    def _rival() -> None:
        rows = _ids(0, 3)
        won.append(estate.creating(table, rows, based=based) if beaten_by == "a-create" else commit_first_version(estate.client, estate.s3, table, rows))

    with pytest.MonkeyPatch.context() as racing:
        racing.setattr(commit_attempts, "_attempts", exported.meter.create_counter("catalog.commit.attempts"))
        lands(racing, _rival)
        lost = estate.creating(table, _ids(3, 9), based=based)

    assert ([winner.status_code for winner in won], lost.status_code, lost.json().get("code")) == ([200], 409, ErrorCode.TABLE_ALREADY_EXISTS), lost.text
    counted = {tuple(point.values()): count for point, count in exported.points("catalog.commit.attempts")}
    winner = "catalog" if beaten_by == "a-create" else "client"
    assert counted == {(winner, "create_table", "landed"): 1, ("catalog", "create_table", "lost"): 1}
    location = str(estate.client.post(f"/v1/table/{quote(table, safe='$')}/describe", json={}).json()["location"])
    standing = lance.dataset(location, storage_options=estate.key.in_clear())
    assert (len(standing.versions()), standing.to_table()) == (1, _ids(0, 3))
    made = standing.read_transaction(1)
    assert made is not None
    assert seeding.commit_authors_of(catalog_database.url, _uuid_of(estate, table)) == [(made.uuid, 1)], "the loser left an author of its own"
    held = estate.keys(estate.second, "")
    at_the_root = estate.keys(estate.bucket, f"{location.removeprefix(f'{estate.root}/')}/data/")
    assert (len(at_the_root), len(held)) == ((0, 2) if based else (2, 0)), "precondition: both creates uploaded a file"
    passed = estate.maintained(table, location, now=datetime.now(UTC) + timedelta(days=8))
    assert (passed.error, passed.refused, estate.keys(estate.second, "")) == (None, None, held), passed
    assert estate.client.post(f"/v1/table/{quote(table, safe='$')}/count_rows", json={}).text == "3"
    assert _dropped_whole(estate, catalog_database.url, table) == {}, "the drop left a create's data file on the base"


@pytest.mark.parametrize("replaced", [pytest.param(True, id="another-table-took-the-name"), pytest.param(False, id="the-table-kept-its-name")])
def test_a_create_that_outlives_its_lease_lands_only_in_the_table_it_was_given(
    estate: _Estate, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """In another table its version would name data files at the old location, which that table cannot read."""
    table = f"lance_catalog$db$o{uuid.uuid4().hex[:8]}"
    estate.door(table, "declare")
    before = _uuid_of(estate, table)

    def _rival() -> None:
        seeding.age_table_step(catalog_database.url, before, by=2 * LEASE)
        assert estate.client.portal is not None
        estate.client.portal.call(owed_steps.tick, Tick(app_of(estate.client), get_settings()))
        if replaced:
            estate.door(table, "drop")
            estate.door(table, "declare")

    _while_it_uploads(monkeypatch, _rival)
    late = estate.creating(table, _ids(0, 3), based=False)

    after = _uuid_of(estate, table)
    assert (after != before) == replaced, "precondition: another table took the name while the create uploaded"
    assert (late.status_code, len(estate.keys(estate.bucket, f"{after}/_versions/"))) == ((409, 0) if replaced else (200, 1)), late.text
    assert estate.creating(table, _ids(3, 9), mode="ExistOk", based=False).status_code == 200
    assert estate.client.post(f"/v1/table/{quote(table, safe='$')}/count_rows", json={}).text == ("6" if replaced else "3")


@pytest.mark.parametrize("refused", [pytest.param(False, id="in-the-request"), pytest.param(True, id="by-the-catalog-when-the-request-could-not")])
def test_an_undeclared_create_that_fails_after_its_upload_leaves_nothing_on_the_base(
    estate: _Estate, catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, refused: bool
) -> None:
    table = f"lance_catalog$db$f{uuid.uuid4().hex[:8]}"
    refusals = iter([OSError("the store refused the delete")] if refused else [])
    delete_objects = data_directories.delete_objects

    def _refused_at_first(uri: str, storage_options: StorageOptions, paths: list[str]) -> None:
        if (refusal := next(refusals, None)) is not None:
            raise refusal
        delete_objects(uri, storage_options, paths)

    monkeypatch.setattr(data_directories, "delete_objects", _refused_at_first)
    uploaded: list[str] = []

    def _uncommitted(_patched: pytest.MonkeyPatch, key: str) -> None:
        uploaded.append(key)
        for version in estate.keys(estate.bucket, f"{key}/_versions/"):
            estate.s3.delete_object(Bucket=estate.bucket, Key=version)
        raise StoreUnansweredError("the store did not answer the write", response={})

    with _writes_after(_uncommitted):
        failed = estate.creating(table, _ids(0, 3))

    assert (failed.status_code, len(uploaded)) == (500, 1), failed.text
    assert (estate.keys(estate.second, "") != {}) == refused, "the request left the create's data file on the base"
    table_uuid = uploaded[0].rsplit("/", 1)[-1]
    assert seeding.owed_tables(catalog_database.url) == ([table_uuid] if refused else [])
    if refused:
        seeding.age_table_step(catalog_database.url, table_uuid, by=2 * LEASE)
        assert estate.client.portal is not None
        estate.client.portal.call(owed_steps.tick, Tick(app_of(estate.client), get_settings()))
    assert estate.keys(estate.second, "") == {}, "the catalog ended the create and left its data file on the base"
    assert estate.creating(table, _ids(0, 1)).status_code == 200, "the name is not free again"


class _Warehoused(_Estate):
    """The same, with a project, and a namespace in a warehouse that has its own bucket."""

    def __init__(self, url: str, client: TestClient, bucket: str, second: str, database: Database) -> None:
        self.database = database
        self.url = url
        self.client = client
        self.bucket = bucket
        self.second = second
        self.root = f"s3://{bucket}"
        self.data_base = f"s3://{second}/data"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3 = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        suffix = uuid.uuid4().hex[:8]
        self.warehouse = f"wh{suffix}"
        self.namespace = f"{self.warehouse}$ns{suffix}"
        assert client.post("/management/v1/projects", json={"id": f"p{suffix}"}).status_code == 200
        assert client.post("/management/v1/warehouses", json={"id": self.warehouse, "project": f"p{suffix}"}).status_code == 200
        made = client.post(f"/v1/namespace/{self.namespace}/create", json={})
        assert made.status_code == 200, made.text


@pytest.fixture
def warehoused(moto_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database) -> Iterator[_Warehoused]:
    suffix = uuid.uuid4().hex[:10]
    bucket, second = f"estate-{suffix}", f"base-{suffix}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for name in (bucket, second):
        s3.create_bucket(Bucket=name)
    for name, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_MULTIBASE_DATA_BASES": f"s3://{second}/data",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_TRASH_GRACE_DAYS": "1",
    }.items():
        monkeypatch.setenv(name, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield _Warehoused(moto_url, client, bucket, second, maintenance_database)
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("door", "trashed", "purge"),
    [
        pytest.param("table", False, True, id="a-destructive-drop"),
        pytest.param("namespace", False, True, id="a-namespace-cascade"),
        pytest.param("warehouse", True, True, id="a-warehouse-cascade-over-a-trashed-table"),
        pytest.param("warehouse", False, False, id="a-warehouse-cascade-keeping-its-bucket-over-a-live-table"),
        pytest.param("warehouse", True, False, id="a-warehouse-cascade-keeping-its-bucket-over-a-trashed-table"),
    ],
)
def test_every_door_that_ends_a_tables_bytes_ends_its_data_directory_with_them(  # noqa: PLR0913 — the case and what it reads
    warehoused: _Warehoused, door: str, trashed: bool, purge: bool, caplog: pytest.LogCaptureFixture, catalog_database: PostgresDatabase
) -> None:
    """Purging the warehouse's bucket does not reach the data directory, which lies in another. A delete that keeps the
    bucket keeps the directory too."""
    table = f"{warehoused.namespace}$t"
    location = warehoused.create(table, _ids(0, 3))
    table_uuid = str(warehoused.client.post(f"/v1/table/{quote(table, safe='$')}/describe", json={}).json()["properties"][UUID_PROPERTY])
    directory = warehoused.directory(location)
    created = warehoused.files(directory)
    assert created, "precondition: the create put the table's fragments in its data directory"
    bucket, _, root_key = location.removeprefix("s3://").partition("/")
    removed = sorted([*(f"{bucket}/{key}" for key in warehoused.keys(bucket, f"{root_key}/")), *(f"{directory}/{name}" for name in created)])
    caplog.set_level(logging.INFO, logger=FILE_AUDIT_LOGGER)
    if trashed:
        warehoused.door(table, "drop")

    match door:
        case "table":
            answer = warehoused.client.post(f"/v1/table/{quote(table, safe='$')}/drop", params={"purge": "true"}, json={})
        case "namespace":
            answer = warehoused.client.post(f"/v1/namespace/{warehoused.namespace}/drop", params={"purge": "true"}, json={"behavior": "Cascade"})
        case _:
            answer = warehoused.client.delete(
                f"/management/v1/warehouses/{warehoused.warehouse}", params={"cascade": "true", "purge_bucket": str(purge).lower()}
            )

    assert answer.status_code == 200, answer.text
    if door in {"table", "namespace"}:
        # These two doors leave the bytes to the table's trash task.
        assert warehoused.files(directory) == created, "the request deleted the table's data directory"
        residue_task.reclaim(
            warehoused.client, warehoused.database, catalog_database.url, table_uuid, residue_task.settings_on(warehoused.url, warehoused.bucket)
        )
    assert warehoused.files(directory) == ({} if purge else created)
    if door in {"table", "namespace"}:
        assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a file the drop removed has no delete line of its own"
    # A live table whose bytes are kept can be registered again, which needs its base record.
    assert (base_registry.read_base_record(warehoused.database, location) is not None) == (not purge and not trashed)


def test_a_purging_warehouse_cascade_whose_directory_delete_fails_finishes_it_when_reissued(warehoused: _Warehoused, monkeypatch: pytest.MonkeyPatch) -> None:
    table = f"{warehoused.namespace}$t"
    location = warehoused.create(table, _ids(0, 3))
    directory = warehoused.directory(location)
    refusals = iter([OSError("the store refused the delete")])
    delete_objects = data_directories.delete_objects

    def _refused_once(uri: str, storage_options: StorageOptions, paths: list[str]) -> None:
        if (refusal := next(refusals, None)) is not None:
            raise refusal
        delete_objects(uri, storage_options, paths)

    monkeypatch.setattr(data_directories, "delete_objects", _refused_once)
    cascade = partial(warehoused.client.delete, f"/management/v1/warehouses/{warehoused.warehouse}", params={"cascade": "true", "purge_bucket": "true"})
    refused = cascade()
    assert refused.status_code == 503, f"precondition: the refused delete failed the cascade: {refused.text}"

    answer = cascade()

    assert answer.status_code == 200, answer.text
    assert warehoused.files(directory) == {}, "the re-issued cascade left the data directory the failed one did not delete"
    assert base_registry.read_base_record(warehoused.database, location) is None
