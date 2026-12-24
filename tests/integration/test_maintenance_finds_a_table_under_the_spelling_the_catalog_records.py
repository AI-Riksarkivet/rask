"""Maintenance and the catalog find a registered table's files when its location is spelled with percent escapes.

The catalog records the location as a URL, `spelled/r%C3%A4ksm%C3%B6rg%C3%A5s`, and Lance keeps the files under the
decoded key, `spelled/räksmörgås/`. Used as a key as it stands, the recorded location holds nothing, and a table would
look empty.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import boto3
import lance
import pyarrow as pa
import pyarrow.ipc as ipc
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.database import Database
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.records import base_registry
from lakehouse.storage.client import S3Client
from lakehouse.storage.credential import S3KeyPair
from lakehouse.storage.objectfs import dataset_root_probe, lance_storage_options
from maintenance.core.config import MaintenanceSettings
from maintenance.services.purge import objects_held, purge_expired_trash
from maintenance.services.reconcile import CATEGORIES, ReconcileReport
from tests import seeding
from tests.integration.maintenance_vend_doors import CATALOG_URL, catalog_doors
from tests.postgres_server import PostgresDatabase


_ROWS = pa.table({"id": pa.array([1, 2, 3], pa.int64())})

#: One name with letters outside ASCII and one with a space. The catalog escapes both.
_NAMES = [pytest.param("räksmörgås", id="non-ascii"), pytest.param("sp ace", id="a-space")]


class _Estate:
    """The catalog on a bucket of its own, which holds the tables and the catalog's own files, as when deployed."""

    def __init__(self, url: str, client: TestClient, bucket: str, database_url: str) -> None:
        self.database_url = database_url
        self.url = url
        self.client = client
        self.bucket = bucket
        self.root = f"s3://{bucket}"
        self.key = lance_storage_options(url, S3KeyPair(access_key_id="test", secret_access_key=SecretStr("test")), "us-east-1")
        self.s3: S3Client = boto3.client("s3", endpoint_url=url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
        #: The uuid each table's maintenance policy is kept under.
        self.policy_uuids: dict[str, str] = {}
        assert client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200

    def door(self, table: str, action: str, **body: object) -> str:
        answer = self.client.post(f"/v1/table/{quote(table, safe='$')}/{action}", json=body)
        assert answer.status_code == 200, f"{action} {table!r}: {answer.text}"
        return answer.text

    def made(self, table: str) -> None:
        """Create `table` at a location the catalog chooses."""
        path = f"/v1/table/{quote(table, safe='$')}/create"
        answer = self.client.post(path, content=encode_arrow_stream(_ROWS), headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, f"create {table!r}: {answer.text}"

    def reads(self, table: str) -> tuple[int, int]:
        """What a row count and a query answer for `table`."""
        counted = int(self.door(table, "count_rows"))
        queried = self.client.post(f"/v1/table/{quote(table, safe='$')}/query", json={"k": 10, "vector": {}})
        assert queried.status_code == 200, f"query {table!r}: {queried.text}"
        return counted, ipc.open_file(pa.BufferReader(queried.content)).read_all().num_rows

    def registered(self, table: str, name: str) -> str:
        """Write a dataset at the key `spelled/<name>` and register it as `table`. Returns the location the catalog gives."""
        lance.write_dataset(
            _ROWS, f"{self.root}/spelled/{quote(name)}", storage_options=self.key.in_clear(), data_storage_version="2.2", enable_stable_row_ids=True
        )
        assert self.client.post(f"/v1/table/{quote(table, safe='$')}/register", json={"location": f"spelled/{name}"}).status_code == 200
        return str(json.loads(self.door(table, "describe"))["location"])

    def objects(self) -> dict[str, int]:
        """The tables' files in the bucket, with their sizes. The catalog's own files start with `_` and are left out."""
        listed = [entry for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket) for entry in page.get("Contents", [])]
        return {str(entry["Key"]): int(entry["Size"]) for entry in listed if not str(entry["Key"]).startswith("_")}

    def dropped_with_a_branch(self, table: str, name: str) -> dict[str, int]:
        """Register `table`, give it a branch and a maintenance policy, and drop it into the trash. Returns its files."""
        self.registered(table, name)
        self.door(table, "branches/create", name="work")
        answer = self.client.post(f"/management/v1/table/{quote(table, safe='$')}/policy/set", json={"retention_days": 1})
        assert answer.status_code == 200, answer.text
        self.policy_uuids[table] = str(answer.json()["uuid"])
        self.door(table, "drop")
        held = self.objects()
        assert any(f"spelled/{name}/tree/work/" in key for key in held), f"precondition: the branch is held: {sorted(held)}"
        assert all(key.startswith(f"spelled/{name}/") for key in held), f"precondition: pylance keeps the table under the decoded key: {sorted(held)}"
        return held

    def recorded(self, table: str) -> dict[str, Any]:
        """The trash record of `table`."""
        dropped = [row for row in seeding.trashed(self.database_url) if row["dropped_as"] == table]
        assert len(dropped) == 1, f"precondition: the drop of {table!r} left one row: {dropped}"
        return dropped[0]

    def recorded_location(self, table: str) -> str:
        """The location in the trash record of `table`, as the catalog spells it."""
        return str(self.recorded(table)["location"])


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> Iterator[_Estate]:
    bucket = f"spelled-{uuid.uuid4().hex[:10]}"
    boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1").create_bucket(Bucket=bucket)
    for name, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{bucket}",
        "LANCE_CONTROL_ROOT": f"s3://{bucket}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_TRASH_GRACE_DAYS": "1",
    }.items():
        monkeypatch.setenv(name, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield _Estate(moto_url, client, bucket, catalog_database.url)
    get_settings.cache_clear()


@pytest.mark.parametrize("door", ["table", "namespace"])
@pytest.mark.parametrize("made", [pytest.param(True, id="catalog-made"), pytest.param(False, id="registered")])
def test_a_dropped_table_answers_its_reads_after_its_undrop(estate: _Estate, made: bool, door: str) -> None:
    table = "lance_catalog$db$räksmörgås"
    if made:
        estate.made(table)
    else:
        estate.registered(table, "räksmörgås")
    if door == "table":
        estate.door(table, "drop")
        undropped = estate.client.post(f"/management/v1/table/{quote(table, safe='$')}/undrop")
    else:
        assert estate.client.post("/v1/namespace/lance_catalog$db/drop", json={"behavior": "Cascade"}).status_code == 200
        undropped = estate.client.post("/management/v1/namespace/lance_catalog$db/undrop")
    assert undropped.status_code == 200, undropped.text

    assert estate.reads(table) == (3, 3)


def test_a_commit_deletes_the_manifest_it_was_judged_by_where_the_store_keeps_it(estate: _Estate) -> None:
    table = "lance_catalog$db$räksmörgås"
    estate.registered(table, "räksmörgås")

    merged = estate.client.post(
        f"/v1/table/{quote(table, safe='$')}/merge_insert?on=id&when_not_matched_insert_all=true",
        content=encode_arrow_stream(pa.table({"id": pa.array([4], pa.int64())})),
        headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE},
    )

    assert merged.status_code == 200, merged.text
    manifests = [key for key in estate.objects() if key.startswith("spelled/räksmörgås/_versions/")]
    assert len(manifests) == 2, f"one manifest a version, and none left detached: {sorted(manifests)}"


@pytest.mark.parametrize("name", _NAMES)
def test_an_expired_record_reclaims_its_table_under_every_spelling_of_its_location(
    estate: _Estate, catalog_database: PostgresDatabase, maintenance_database: Database, name: str
) -> None:
    table = f"lance_catalog$db${name}"
    held = estate.dropped_with_a_branch(table, name)
    dropped = estate.recorded(table)
    location = str(dropped["location"])
    policy_uuid = estate.policy_uuids[table]
    policy = seeding.read_policy(catalog_database.url, "table", policy_uuid)
    assert policy is not None, "precondition: the drop kept the policy for an undrop"
    # The time of the last maintenance pass, from before the drop.
    seeding.put_cadence_stamp(catalog_database.url, policy, table_uuid=policy_uuid, uri=location, at=datetime.now(UTC))
    now = datetime.now(UTC)
    aged, released = now - timedelta(days=29), now - timedelta(days=28)
    seeding.put_trash(catalog_database.url, str(dropped["object_uuid"]), name=table, dropped_at=aged - timedelta(days=7), deadline=aged, released_at=released)
    # A new table under the dropped one's name, which the purge must leave alone.
    estate.made(table)
    standing = {key: size for key, size in estate.objects().items() if not key.startswith("spelled/")}
    assert standing, "precondition: the table created since holds bytes"
    report = ReconcileReport(
        checked_at=datetime.now(UTC).isoformat(),
        counts=dict.fromkeys(CATEGORIES, 0),
        total=0,
    )
    settings = MaintenanceSettings.model_validate(
        {
            "s3_endpoint": estate.url,
            "s3_access_key_id": "test",
            "s3_secret_access_key": "test",
            "s3_bucket": estate.bucket,
            "control_root": estate.root,
            "trash_purge_enabled": True,
            "catalog_url": CATALOG_URL,
        }
    )

    with catalog_doors(estate.client):
        purging = purge_expired_trash(settings, database=maintenance_database, report=report, control=NoopControlEmitter(), data_roots={estate.root})
        out = asyncio.run(purging)

    assert out.refused == [], out.refused
    assert [(purged.id, purged.bytes_deleted, purged.files_deleted) for purged in out.purged] == [(table, sum(held.values()), len(held))]
    # The purge deletes by key, so it leaves no directory marker beside the table.
    assert [key for key in estate.objects() if key.startswith(f"spelled/{name}/")] == [], "the purge left bytes of the table it reclaimed"
    assert [row for row in seeding.trashed(catalog_database.url) if row["dropped_as"] == table] == [], "the row outlived its purge"
    assert estate.reads(table) == (3, 3), "the purge reached the table created since under the name"
    assert {key: size for key, size in estate.objects().items() if not key.startswith("spelled/")} == standing
    assert seeding.read_policy(catalog_database.url, "table", policy_uuid) is None, "the policy outlived the table it governed"
    assert seeding.read_cadence_stamp(catalog_database.url, table_uuid=policy_uuid, uri=location) is None, "the table's maintenance stamp outlived it"
    assert base_registry.read_base_record(maintenance_database, location) is None, "the table's base record outlived its bytes"


@pytest.mark.parametrize("name", _NAMES)
def test_the_tombstone_probe_counts_every_object_a_record_still_names(estate: _Estate, name: str) -> None:
    table = f"lance_catalog$db${name}"
    held = estate.dropped_with_a_branch(table, name)

    counted = objects_held(estate.recorded_location(table), estate.key)

    assert counted == len(held), f"the probe counted {counted} of the {len(held)} objects the record names: {sorted(held)}"


def test_the_compaction_gate_finds_a_dataset_rooted_at_a_base_in_the_catalogs_spelling(estate: _Estate) -> None:
    location = estate.registered("lance_catalog$db$räksmörgås", "räksmörgås")
    assert "%C3%A4" in location, f"precondition: the catalog answers the location percent-encoded: {location}"

    rooted = dataset_root_probe(f"{estate.root}/a1b2c3d4_db$cleaned", estate.key)(location)

    assert rooted is True, f"{location} reads as no dataset root while pylance opens a dataset there"
