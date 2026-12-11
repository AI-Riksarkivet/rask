"""The catalog's own sessions on a test's database, as the server shows them in ``pg_stat_activity``.

Each is named by the application name every connection of the catalog's pool reports
(:data:`catalog.core.config.DATABASE_APPLICATION_NAME`), so a test stages a race or a held connection on the database by
waiting for the server to show the catalog's sessions where the test holds them, never by sleeping.
"""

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
    """Return once ``count`` of the catalog's sessions on ``database`` (or those reporting ``application``, another
    service's pool) wait on a lock (of the kind ``event`` names, the ``wait_event`` of ``pg_stat_activity``: ``relation``,
    ``advisory``; any kind where none), or as soon as ``unless`` holds (a request that would wait has its answer instead),
    or fail after 20 s."""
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
    """Return the one of the backends ``among`` (each a connection the test holds a lock on, by its ``backend_pid``) a
    session of the catalog's waits on, once one does, or fail after 20 s: which of several held locks a request reached."""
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
    """End every session of the catalog's on ``database`` that holds a transaction open between its statements, as a lost
    connection or the server's idle-in-transaction timeout ends one; how many it ended."""
    with psycopg.connect(database.url, autocommit=True) as ender:
        ended = ender.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND application_name = %s AND state = 'idle in transaction'",
            (DATABASE_APPLICATION_NAME,),
        ).fetchall()
    return sum(1 for (done,) in ended if done)
