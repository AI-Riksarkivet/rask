"""A database pool exports when its credential was issued and how often it should be renewed, which an alert compares.

A pod started later gets the same credential in new files, so the issue time is read from the stamp among them and never
from the files' own times.
"""

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from lakehouse.database import DatabaseSettings, open_database
from tests import database_credentials
from tests.pool_metrics import exported_pools


#: The name this test's pool reports its connections under.
_APPLICATION_NAME = "rask-test"


def _issued(username: str, at: datetime) -> database_credentials.IssuedCredential:
    """A credential issued `at`; no login uses it, because the pool is never asked for a connection."""
    return database_credentials.IssuedCredential(username=username, password="unused", base="rask_catalog", valid_until=at + timedelta(hours=1), issued_at=at)


@pytest.mark.asyncio
async def test_a_pool_exports_its_credentials_issue_time_whenever_its_files_were_written_and_the_refresh_git_declares(
    pool_metrics: InMemoryMetricReader, tmp_path: Path
) -> None:
    # Issued 2000 s ago and written into the files now, as for a pod started now.
    stale = _issued("v-test-stale", datetime.now(UTC) - timedelta(seconds=2000))
    database_credentials.render(tmp_path, stale)
    settings = DatabaseSettings.model_validate(
        {
            "database_host": "127.0.0.1",
            "database_port": 1,
            "database_name": "catalog",
            "database_credentials_dir": tmp_path,
            "database_credentials_refresh_seconds": 600,
            "database_role": "rask_catalog",
        }
    )
    pool = open_database(settings, application_name=_APPLICATION_NAME)
    try:
        mounted = exported_pools(pool_metrics)[f"{_APPLICATION_NAME}@127.0.0.1:1/catalog"]
        database_credentials.render(tmp_path, _issued("v-test-renewed", datetime.now(UTC)))
        renewed = exported_pools(pool_metrics)[f"{_APPLICATION_NAME}@127.0.0.1:1/catalog"]
    finally:
        await pool.dispose()

    assert (mounted.credential_issued, mounted.credential_refresh, renewed.credential_issued) == (
        int(stale.issued_at.timestamp()),
        600,
        pytest.approx(time.time(), abs=60),
    )
