"""A table's maintenance pass that fails is read back at the table's tasks door, with its step, its class and how many
passes in a row failed, and a pass that runs again clears it (#908).

Maintenance writes each pass's outcome as the table's last, a row it keeps in the catalog's database
(`lakehouse.records.maintenance_outcomes`), and the catalog serves it at ``GET /management/v1/table/{id}/tasks``, told by
a fixed summary and never by the failure's own message, which may name a location or a store's answer.

ONE ESTATE, ON MOTO: the real catalog served by uvicorn over a fresh bucket, and maintenance's own pass over the table it
made, on the same database under maintenance's own credential. The pass fails by opening a table whose latest manifest
is not one, as a store handing back other bytes than were written makes it.
"""

import uuid
from collections.abc import Iterator
from urllib.parse import quote

import boto3
import httpx
import psycopg
import pyarrow as pa
import pytest
from psycopg import sql

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream
from lakehouse.naming import UUID_PROPERTY
from maintenance.core.config import MaintenanceSettings
from maintenance.services import table_pass
from maintenance.services.table_pass import TableTask
from tests.integration.maintenance_vend_doors import CATALOG_URL, described_by, maintain_tier_door
from tests.live_server import serve
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import ROLES, PostgresDatabase


_TABLE = "lance_catalog$db$t"


class _Estate:
    """The catalog on a fresh bucket, and maintenance's pass of its table on the same store and database."""

    def __init__(self, url: str, client: httpx.Client, bucket: str, maintenance: OpenedPool) -> None:
        self.client = client
        self.bucket = bucket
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
            }
        )

    def passed(self, table_uuid: str, location: str, *, datasets: bool = True) -> None:
        """Maintenance's own pass of the table, as its task runs it (`table_pass.run_table_pass`); ``datasets`` false for a
        pass held a retry out before it passed any."""
        with maintain_tier_door(described_by(self.client)):
            outcome = table_pass.run_table_pass(TableTask(uuid=table_uuid, location=location), self.settings, database=self.maintenance)
        assert outcome.ended is None and bool(outcome.results) is datasets, outcome

    def tasks(self) -> dict[str, object]:
        answer = self.client.get(f"/management/v1/table/{quote(_TABLE, safe='$')}/tasks")
        assert answer.status_code == 200, answer.text
        return answer.json()

    def last_pass(self, *keys: str) -> dict[str, object]:
        """``keys`` of the table's last pass as its tasks door answers it, each ``None`` where the door names none."""
        last = self.tasks().get("maintenance") or {}
        assert isinstance(last, dict)
        return {key: last.get(key) for key in keys}


@pytest.fixture
def estate(moto_url: str, monkeypatch: pytest.MonkeyPatch, opened_maintenance_pool: OpenedPool) -> Iterator[_Estate]:
    bucket = f"lh636-{uuid.uuid4().hex[:10]}"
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
    """Two passes over a table whose latest manifest does not open each fail at ``open``, counted in a row; once the
    manifest is the table's again, the next pass leaves the table's last outcome ``ok``. A pass that cannot read the
    policy governing the table, its grant on the policies revoked as an operator would, passes no dataset and is read
    failed as the pass's. The door names the step, the failure's class and a fixed summary, and never the failure's
    message."""
    assert estate.client.post("/v1/namespace/lance_catalog$db/create", json={}).status_code == 200
    rows = encode_arrow_stream(pa.table({"id": pa.array([1, 2], pa.int64())}))
    created = estate.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/create", content=rows, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert created.status_code == 200, created.text
    location = str(created.json()["location"])
    table_uuid = str(estate.client.post(f"/v1/table/{quote(_TABLE, safe='$')}/describe", json={}).json()["properties"][UUID_PROPERTY])
    assert estate.tasks() == {"trash": []}, "no pass ran on the table yet"

    prefix = f"{location.removeprefix(f's3://{estate.bucket}/').rstrip('/')}/_versions/"
    (manifest,) = [item["Key"] for item in estate.s3.list_objects_v2(Bucket=estate.bucket, Prefix=prefix)["Contents"]]
    held = estate.s3.get_object(Bucket=estate.bucket, Key=manifest)["Body"].read()
    estate.s3.put_object(Bucket=estate.bucket, Key=manifest, Body=b"not a manifest")
    estate.passed(table_uuid, location)
    estate.passed(table_uuid, location)

    assert estate.last_pass("outcome", "failed_at", "summary", "consecutive_failures") == {
        "outcome": "failed",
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
