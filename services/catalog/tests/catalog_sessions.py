"""The catalog's own sessions on a test's database, as the server shows them in ``pg_stat_activity``.

Each is named by the application name every connection of the catalog's pool reports
(:data:`catalog.core.database.APPLICATION_NAME`), so a test stages a race or a held connection on the database by
waiting for the server to show the catalog's sessions where the test holds them, never by sleeping.
"""

import time

import psycopg
import pytest

from catalog.core.database import APPLICATION_NAME
from tests.postgres_server import PostgresDatabase


def until_waiting_on_a_lock(database: PostgresDatabase, count: int) -> None:
    """Return once ``count`` of the catalog's sessions on ``database`` wait on a lock, or fail after 20 s."""
    deadline = time.monotonic() + 20
    with psycopg.connect(database.url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            row = watcher.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name = %s AND wait_event_type = 'Lock'",
                (APPLICATION_NAME,),
            ).fetchone()
            if row is not None and row[0] == count:
                return
            time.sleep(0.05)
    pytest.fail(f"{count} of the catalog's sessions never waited on the held lock together")
