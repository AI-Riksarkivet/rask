"""The catalog's sessions on a test's database, found by application name, so a test stages a race by waiting until the
server shows them blocked instead of sleeping."""

import time
from collections.abc import Callable

import psycopg
import pytest

from catalog.core.config import DATABASE_APPLICATION_NAME
from tests.postgres_server import PostgresDatabase


def until_waiting_on_a_lock(
    database: PostgresDatabase,
    count: int,
    *,
    unless: Callable[[], bool] = lambda: False,
    event: str | None = None,
    application: str = DATABASE_APPLICATION_NAME,
) -> None:
    """Wait until exactly `count` sessions of the catalog wait on a lock, or fail after 20 s.

    Args:
        unless: Return early once this holds, for a request that may be answered without waiting.
        event: The `wait_event` of `pg_stat_activity` to count (`relation`, `advisory`); any when None.
        application: The application name of another service's pool to watch instead.
    """
    deadline = time.monotonic() + 20
    with psycopg.connect(database.url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            row = watcher.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND application_name = %s"
                " AND wait_event_type = 'Lock' AND (%s::text IS NULL OR wait_event = %s)",
                (application, event, event),
            ).fetchone()
            if (row is not None and row[0] == count) or unless():
                return
            time.sleep(0.05)
    pytest.fail(f"{count} of the {application} sessions never waited on the held lock together")


def until_blocked_by(database: PostgresDatabase, among: set[int]) -> int:
    """The one of the test's own backend pids `among` that a session of the catalog waits on; fails after 20 s."""
    deadline = time.monotonic() + 20
    with psycopg.connect(database.url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            rows = watcher.execute(
                "SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity WHERE datname = current_database() AND application_name = %s",
                (DATABASE_APPLICATION_NAME,),
            ).fetchall()
            blocking = {pid for (pid,) in rows} & among
            if len(blocking) == 1:
                return blocking.pop()
            time.sleep(0.05)
    pytest.fail(f"no session of the catalog's waited on one of {sorted(among)}")


def end_open_transactions(database: PostgresDatabase) -> int:
    """End every session of the catalog that is idle in a transaction, as a lost connection would; returns how many."""
    with psycopg.connect(database.url, autocommit=True) as ender:
        ended = ender.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND application_name = %s AND state = 'idle in transaction'",
            (DATABASE_APPLICATION_NAME,),
        ).fetchall()
    return sum(1 for (done,) in ended if done)
