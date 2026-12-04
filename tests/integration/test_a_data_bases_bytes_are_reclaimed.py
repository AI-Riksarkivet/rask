"""[[LH-286]] A table's bytes on a data base are reclaimed as its root's are: by version expiry, and by every path that ends it.

LANCE'S OWN CLEANUP IS ROOT-SCOPED. Measured on pylance 13.0.0: after an overwrite of a table whose fragments sit on a
non-root data base, ``cleanup_old_versions(older_than=0, delete_unverified=True)`` removed every superseded version and
none of the base's files, which ``lance_docs/lance/guide/read_and_write.md:912`` says it would delete. A branch of such a table inherits
the base under the same id and appends into the same directory, and a delete leaves the base fragment referenced
behind a root ``_deletions/`` vector. Each table holds its own directory beneath an approved base ([[LH-252]]), and its
base record names it, so maintenance reclaims that directory itself.

One estate on moto: the catalog with one approved data base on a second bucket, each table made, overwritten, branched
and dropped through its doors, so its base record and its directory claim are the catalog's own. Each claim:

- the expiry pass deletes a base file no version of main or of any branch references once it is older than Lance's
  unverified-file age (7 days, ``lance_docs/lance/guide/read_and_write.md:1038-1045``), keeps one a branch still references and every file
  younger than that age, and reports the base fragment a deleted row keeps alive, which only a compaction could rewrite;
- the purge of an expired trashed table deletes its data directory with its root, then forgets its base record and
  releases the directory's claim, also where an earlier tick released it, and writes no directory marker under a prefix
  maintenance may not write ([[LH-535]]); a directory no claim names the
  table on is left to whoever's bytes it holds while the table is still purged: a record written before [[LH-252]]
  named the approved base itself, which every table naming it shared;
- every catalog door that ends a table's bytes deletes its data directory before the record that names it goes: a
  destructive drop, a destroyed namespace cascade, and a purging warehouse cascade over a live table and over a trashed
  one, since the base is no part of the bucket the cascade purges; a cascade keeping its bucket keeps the directory, and
  a purging cascade whose directory delete fails deletes it when re-issued.
"""

import asyncio
import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import quote

import boto3
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.lancekit.base_refs import normalise
from lakehouse.naming import UUID_PROPERTY
from lakehouse.records import base_registry, data_directories, location_claims
from lakehouse.records.base_registry import BaseOrigin, BaseRole, RecordedBase
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import lance_storage_options
from lakehouse.storage.options import StorageOptions
from lakehouse.storage.stored_objects import FILE_AUDIT_LOGGER
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.due import TableIds
from maintenance.services.expiry import DatasetResult
from maintenance.services.naming import claim_store, policy_owners
from maintenance.services.plan import PlanContext
from maintenance.services.purge import purge_expired_trash
from maintenance.services.reconcile import CATEGORIES, ReconcileReport
from tests import seeding
from tests.integration import residue_task
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors, described_by, maintain_tier_door
from tests.postgres_server import PostgresDatabase


def _deleted(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The store paths rask's own deletes recorded, one line per object ([[LH-232]])."""
    return [
        str(getattr(record, "file_audit.path"))
        for record in caplog.records
        if record.name == FILE_AUDIT_LOGGER and getattr(record, "file_audit.mode", None) == "delete"
    ]


def _ids(start: int, stop: int) -> pa.Table:
    return pa.table({"id": pa.array(range(start, stop), pa.int64())})


class _Estate:
    """The catalog on a fresh bucket, its namespace and control root, with one approved data base on a second bucket."""

    def __init__(self, url: str, client: TestClient, bucket: str, second: str, database: Database) -> None:
        self.database = database
        self.url = url
        self.client = client
        self.bucket = bucket
        self.second = second
        self.root = f"s3://{bucket}"
        self.data_base = f"s3://{second}/data"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        self.registry = base_registry.BaseRegistry(control_root=self.root, storage_options=self.key)
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def create(self, table: str, rows: pa.Table, *, mode: str | None = None) -> str:
        """``table`` written through the create door with its fragments on the data base; the location it answered."""
        params = {"data_base": self.data_base, **({"mode": mode} if mode else {})}
        answer = self.client.post(
            f"/v1/table/{quote(table, safe='$')}/create", params=params, content=encode_arrow_stream(rows), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}
        )
        assert answer.status_code == 200, answer.text
        return str(answer.json()["location"])

    def door(self, table: str, action: str, **body: object) -> None:
        answer = self.client.post(f"/v1/table/{quote(table, safe='$')}/{action}", json=body)
        assert answer.status_code == 200, f"{action} {table!r}: {answer.text}"

    def directory(self, location: str) -> str:
        """The one data directory the table at ``location`` holds, as its base record names it."""
        record = base_registry.read_base_record(self.registry, location)
        assert record is not None, "precondition: the create recorded the table's bases"
        directories = [entry.path for entry in record.entries if entry.role is base_registry.BaseRole.DATA]
        assert len(directories) == 1, f"precondition: one data directory, under the approved base: {record}"
        return directories[0]

    def keys(self, bucket: str, prefix: str) -> dict[str, int]:
        """Every object under ``prefix`` in ``bucket`` and its size."""
        pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
        return {str(entry["Key"]): int(entry["Size"]) for page in pages for entry in page.get("Contents", [])}

    def files(self, directory: str) -> dict[str, int]:
        """The objects under a data directory, keyed by their name within it."""
        bucket, _, prefix = directory.partition("/")
        return {key.removeprefix(f"{prefix}/"): size for key, size in self.keys(bucket, f"{prefix}/").items()}

    def maintenance(self, **extra: object) -> MaintenanceSettings:
        return MaintenanceSettings.model_validate(
            {
                "s3_endpoint": self.url,
                "s3_access_key_id": "test",
                "s3_secret_access_key": "test",
                "s3_bucket": self.bucket,
                "policy_root": self.root,
                "control_root": self.root,
                **extra,
            }
        )

    def maintained(self, table: str, location: str, *, now: datetime) -> DatasetResult:
        """Maintenance's own pass on the table at ``location``, every version but the current one reclaimable, as of ``now``."""
        # The uuid of each row above the table, the warehouse's own among them, as its `__manifest` row holds it.
        described = {name: self.client.post(f"/v1/namespace/{name}/describe", json={}) for name in ("lance_catalog", "lance_catalog$db")}
        assert [answer.status_code for answer in described.values()] == [200, 200], [answer.text for answer in described.values()]
        settings = self.maintenance(min_versions_to_expire=1, catalog_url=CATALOG_URL)
        ids = TableIds(
            by_location={normalise(location): table},
            namespace_uuids={name: str(answer.json()["properties"][UUID_PROPERTY]) for name, answer in described.items()},
        )
        readings = table_pass.PassReadings(
            table_ids=ids,
            context=PlanContext(policies=[], now=now, older_than=timedelta(0)),
            table=table,
            owners=policy_owners(ids, table, claims=claim_store(settings)),
            database=self.database,
        )
        with maintain_tier_door(described_by(self.client)):
            return table_pass.maintain_dataset(location, readings=readings, settings=settings)


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, maintenance_database: Database) -> Iterator[_Estate]:
    suffix = uuid.uuid4().hex[:10]
    bucket, second = f"lh286-{suffix}", f"lh286s-{suffix}"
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
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("days", "superseded_kept"),
    [pytest.param(0, True, id="a-file-younger-than-the-age-is-kept"), pytest.param(8, False, id="a-file-past-the-age-is-reclaimed")],
)
def test_the_expiry_pass_reclaims_a_base_file_nothing_references(estate: _Estate, days: int, superseded_kept: bool, caplog: pytest.LogCaptureFixture) -> None:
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
    # [[LH-232]] Lance's own lines name no transaction file it removes, so the pass records each one.
    removed = sorted(f"{estate.bucket}/{key}" for key in held - set(estate.keys(estate.bucket, transactions)))
    assert removed, "precondition: the pass reclaimed versions, and with them their transaction files"
    assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a transaction file the pass removed has no delete line"


def _clean_report() -> ReconcileReport:
    return ReconcileReport(
        checked_at=datetime.now(UTC).isoformat(),
        counts=dict.fromkeys(CATEGORIES, 0),
        total=0,
    )


def _expired(database_url: str, table: str) -> str:
    """Hold the drop of ``table`` as one a day past its deadline whose grants a release ended; the table's uuid."""
    (dropped,) = [str(row["object_uuid"]) for row in seeding.trashed(database_url) if row["dropped_as"] == table]
    past = datetime.now(UTC) - timedelta(days=1)
    seeding.put_trash(database_url, dropped, name=table, dropped_at=past - timedelta(days=7), deadline=past, released_at=datetime.now(UTC))
    return dropped


@pytest.mark.parametrize(
    "claim",
    [
        pytest.param("held", id="its-claim-held"),
        # A forget interrupted after it released the claims and before it deleted the record leaves the table's own claim
        # released for the tick that finishes the purge.
        pytest.param("released", id="its-claim-released-by-an-earlier-tick"),
    ],
)
def test_the_purge_deletes_a_trashed_tables_data_directory_with_its_root(
    estate: _Estate, maintenance_database: Database, catalog_database: PostgresDatabase, claim: str, caplog: pytest.LogCaptureFixture
) -> None:
    table = f"lance_catalog$db$p{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ids(0, 3))
    estate.create(table, _ids(3, 6), mode="overwrite")
    directory = estate.directory(location)
    claims = location_claims.ClaimStore(control_root=estate.root, storage_options=estate.key)
    root_prefix = f"{location.removeprefix(f'{estate.root}/')}/"
    estate.door(table, "drop")
    held = {**estate.keys(estate.bucket, root_prefix), **estate.files(directory)}
    assert len(estate.files(directory)) == 2, "precondition: the create and the overwrite each left a file on the base"
    dropped = _expired(catalog_database.url, table)
    if claim == "released":
        location_claims.release_directory(claims, directory, uuid=dropped)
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
                control_root=estate.root,
                data_roots={estate.root},
            )
        )

    assert out.refused == [], out.refused
    assert [(purged.id, purged.files_deleted, purged.bytes_deleted) for purged in out.purged] == [(table, len(held), sum(held.values()))]
    assert (estate.keys(estate.bucket, root_prefix), estate.files(directory)) == ({}, {}), "the purge left bytes of the table it reclaimed"
    assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a file the purge removed has no delete line of its own"
    # The reclaim session gets and deletes the base record and puts nothing under `_bases/`, so a store that matches the
    # session's grant as AWS does refuses the marker a record delete would write, and the purge writes none ([[LH-535]]).
    assert {key for key in estate.keys(estate.bucket, "") if key.endswith("/")} <= markers, "the purge wrote a directory marker"
    assert base_registry.read_base_record(estate.registry, location) is None, "the base record outlived the bytes it named"
    assert location_claims.holder(claims, directory) is None


def test_the_purge_leaves_a_directory_no_claim_names_its_table_on_and_still_purges_the_table(
    estate: _Estate, maintenance_database: Database, catalog_database: PostgresDatabase
) -> None:
    table = f"lance_catalog$db$q{uuid.uuid4().hex[:8]}"
    location = estate.create(table, _ids(0, 3))
    root_prefix = f"{location.removeprefix(f'{estate.root}/')}/"
    # The record as a create wrote it before [[LH-252]]: the approved base itself, which no claim gives the table.
    claims = location_claims.ClaimStore(control_root=estate.root, storage_options=estate.key)
    held = location_claims.holder(claims, location)
    assert held is not None, "precondition: the create claimed the table's location"
    base_registry.forget_base_record(estate.registry, location, uuid=held.uuid)
    base_registry.claim_bases(estate.registry, location, [RecordedBase(path=estate.data_base, role=BaseRole.DATA, origin=BaseOrigin.CREATE)])
    estate.door(table, "drop")
    on_the_base = estate.keys(estate.second, "data/")
    _expired(catalog_database.url, table)

    with catalog_doors(estate.client):
        out = asyncio.run(
            purge_expired_trash(
                estate.maintenance(trash_purge_enabled=True, catalog_url=CATALOG_URL),
                database=maintenance_database,
                report=_clean_report(),
                control_root=estate.root,
                data_roots={estate.root},
            )
        )

    assert (out.refused, [purged.id for purged in out.purged]) == ([], [table]), out
    assert (estate.keys(estate.bucket, root_prefix), estate.keys(estate.second, "data/")) == ({}, on_the_base), "the purge reached the shared base"
    assert base_registry.read_base_record(estate.registry, location) is None


class _Warehoused(_Estate):
    """A project, a warehouse with its own bucket and a namespace in it, the data base beside."""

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
        self.registry = base_registry.BaseRegistry(control_root=self.root, storage_options=self.key)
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
    bucket, second = f"lh286w-{suffix}", f"lh286x-{suffix}"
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
        # A purging cascade over a live table is the reissued cascade's, below: it asserts the same three outcomes.
        pytest.param("warehouse", True, True, id="a-warehouse-cascade-over-a-trashed-table"),
        # A cascade keeping its bucket keeps every byte the table had, its data directory included.
        pytest.param("warehouse", False, False, id="a-warehouse-cascade-keeping-its-bucket-over-a-live-table"),
        pytest.param("warehouse", True, False, id="a-warehouse-cascade-keeping-its-bucket-over-a-trashed-table"),
    ],
)
def test_every_door_that_ends_a_tables_bytes_ends_its_data_directory_with_them(  # noqa: PLR0913 — the case and what it reads
    warehoused: _Warehoused, door: str, trashed: bool, purge: bool, caplog: pytest.LogCaptureFixture, catalog_database: PostgresDatabase
) -> None:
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
        # A destructive drop and a destroying cascade leave the bytes to the table's trash task, which deletes the data
        # directory with them and records each object it removes.
        assert warehoused.files(directory) == created, "the request deleted the table's data directory"
        residue_task.reclaim(
            warehoused.client, warehoused.database, catalog_database.url, table_uuid, residue_task.settings_on(warehoused.url, warehoused.bucket)
        )
    assert warehoused.files(directory) == ({} if purge else created)
    if door in {"table", "namespace"}:
        assert sorted(path for path in _deleted(caplog) if path in removed) == removed, "a file the drop removed has no delete line of its own"
    # [[LH-279]] Only a detach that keeps the bytes keeps the record vouching for their bases; a trashed table's goes with its trash.
    assert (base_registry.read_base_record(warehoused.registry, location) is not None) == (not purge and not trashed)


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
    assert base_registry.read_base_record(warehoused.registry, location) is None
