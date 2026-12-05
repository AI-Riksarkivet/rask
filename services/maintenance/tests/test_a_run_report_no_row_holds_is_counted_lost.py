"""A run report no row holds is lost once, counted and logged, and the pass that made it completes.

Maintenance writes each run report as an ``owed`` row of ``rask.events_owed`` for the catalog's relay to publish, and
publishes nothing itself (ADR 0230 §9). A row the catalog's database refuses leaves no report behind it: the pass's emit
phase returns as it does when the row is written, the loss is counted once on `maintenance.lineage_emit.failed` by its
reason, logged with its traceback, and nothing is written for it under the catalog's control root.

Driven through what the worker's process starts with (`maintenance.runtime`), configured as the chart renders it, on the
catalog's database under maintenance's own credential with its INSERT on the table revoked, as an operator's slip would
leave it, and the store a moto bucket of the test's own.
"""

import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import boto3
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase
from tests.undelivered_counts import counting, lost_counts

from lakehouse.governed.signing_key import signing_ready_check
from lakehouse.process.lifecycle import mark_started
from lakehouse.process.supervision import Supervisor
from lakehouse.service_app.factory import build_service_app
from maintenance.services.expiry import DatasetResult
from maintenance.services.table_pass import emit_pass_lineage


def test_a_report_no_row_holds_is_counted_lost_once_and_the_pass_completes(
    monkeypatch: pytest.MonkeyPatch, moto_url: str, tmp_path: Path, caplog: pytest.LogCaptureFixture, maintenance_worker_database: PostgresDatabase
) -> None:
    bucket = f"lake-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.create_bucket(Bucket=bucket)
    token = tmp_path / "projected-rask-object-store-token"
    token.write_text("projected-for-rask-object-store")
    for name, value in {
        "MAINTENANCE_S3_WEB_IDENTITY_TOKEN_FILE": str(token),
        "MAINTENANCE_S3_STS_ENDPOINT": moto_url,
        "MAINTENANCE_S3_ENDPOINT": moto_url,
        "MAINTENANCE_S3_BUCKET": bucket,
        "MAINTENANCE_LINEAGE_EMIT_ENABLED": "true",
    }.items():
        monkeypatch.setenv(name, value)
    with psycopg.connect(maintenance_worker_database.url, autocommit=True) as superuser:
        superuser.execute("REVOKE INSERT ON rask.events_owed FROM rask_maintenance")
    reader = InMemoryMetricReader()
    counting(monkeypatch, MeterProvider(metric_readers=[reader]))
    from maintenance import runtime
    from maintenance.core.config import get_settings

    get_settings.cache_clear()

    @asynccontextmanager
    async def _started(app: FastAPI) -> AsyncGenerator[None]:
        async with (
            Supervisor() as loops,
            runtime.standing(app, get_settings(), loops) as stands,
            runtime.collaborators(app, get_settings(), loops, secrets=stands.secrets, database=stands.database) as held,
        ):
            app.state.held = held
            mark_started(app)
            yield

    worker = build_service_app(
        title="maintenance worker",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_started,
        log=logging.getLogger(__name__),
        ready_check=signing_ready_check(),
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    reclaimed = DatasetResult(uri=f"s3://{bucket}/c0ffee00_acme$events", table_id="acme$events", old_versions_removed=2)

    with TestClient(worker) as client:
        portal = client.portal
        assert portal is not None, "the client was never entered, so the service's lifespan did not run"
        portal.call(emit_pass_lineage, app_of(client).state.held.lineage, [reclaimed])

    get_settings.cache_clear()
    assert lost_counts(reader, service="maintenance", lane="lineage") == {"no_row": 1, "unsigned": 0}
    assert [record.getMessage() for record in caplog.records if record.name == "maintenance.core.lineage_emit" and record.exc_info is not None] == [
        "maintenance_event_unowed"
    ]
    assert s3.list_objects_v2(Bucket=bucket).get("KeyCount") == 0
