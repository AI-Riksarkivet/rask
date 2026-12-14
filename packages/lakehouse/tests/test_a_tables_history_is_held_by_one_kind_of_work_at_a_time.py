"""[[LH-308]] A table's history is held by kinds of work that may share it, never by two that exclude each other, and
every hold ends ([[LH-639]]).

Each hold is a row of ``rask.history_holds`` in the catalog's database, taken by the catalog and by maintenance on
pools of their own, acting as their own base roles. The doors' side, a ref write refused while a reclaim holds the
history and every reclaim refused while a ref write does, is pinned in
``services/catalog/tests/test_tag_and_branch_failures_carry_their_spec_code.py`` and
``tests/integration/test_no_reclaim_deletes_a_version_while_a_ref_is_written.py``; what a table's ending leaves, in
``tests/integration/test_a_deleted_branch_is_kept_whole_until_its_deadline.py``.
"""

import threading
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from lakehouse.database import Database
from lakehouse.records.history_holds import HOLD, HistoryFencedError, HistoryWork, TableHistory
from tests import seeding
from tests.postgres_server import PostgresDatabase


_TABLE = "5f0e9c3a-8b1d-4e2f-a6c7-0d9b8e7f6a5c"


@pytest.fixture
def table(postgres_database: PostgresDatabase, tmp_path: Path) -> str:
    """The uuid of a live table whose row the test's database keeps."""
    seeding.put_table(postgres_database.url, _TABLE, name="lake$raw$t", location=f"file://{tmp_path}/t")
    return _TABLE


@pytest.mark.parametrize(
    ("first", "then", "admitted"),
    [
        pytest.param(HistoryWork.REFS, HistoryWork.REFS, True, id="ref-writes-share-it"),
        pytest.param(HistoryWork.REFS, HistoryWork.RECLAIM, False, id="a-ref-write-refuses-a-reclaim"),
        pytest.param(HistoryWork.RECLAIM, HistoryWork.REFS, False, id="a-reclaim-refuses-a-ref-write"),
        pytest.param(HistoryWork.REFS, HistoryWork.BRANCH, True, id="a-branch-create-shares-it-with-a-ref-write"),
        pytest.param(HistoryWork.BRANCH, HistoryWork.BRANCH, False, id="a-branch-create-holds-it-alone-of-its-kind"),
        pytest.param(HistoryWork.REFS, HistoryWork.HIDDEN, False, id="hidden-branch-work-waits-for-a-ref-write"),
        pytest.param(HistoryWork.HIDDEN, HistoryWork.HIDDEN, False, id="hidden-branch-work-holds-it-alone"),
    ],
)
def test_a_take_shares_the_history_with_work_of_a_kind_it_admits_and_is_refused_by_any_other(
    table: str, catalog_pool: Database, maintenance_database: Database, first: HistoryWork, then: HistoryWork, admitted: bool
) -> None:
    TableHistory(database=catalog_pool, table_uuid=table).take(first)

    try:
        TableHistory(database=maintenance_database, table_uuid=table).take(then)
    except HistoryFencedError:
        taken = False
    else:
        taken = True

    assert taken is admitted


def test_two_takes_at_once_that_exclude_each_other_admit_one(
    table: str, postgres_database: PostgresDatabase, catalog_pool: Database, maintenance_database: Database
) -> None:
    """A ref write on the catalog's pool and a reclaim on maintenance's insert two different rows, so each would judge the
    table's holds without the other's under READ COMMITTED; the table's lock orders them, and the second refuses.

    The race is staged on the table's row: the test locks it, so a take that has judged the holds waits at its insert's
    foreign-key check, holding what it took, until both takes wait on a lock."""
    answers: dict[HistoryWork, str] = {}

    def take(database: Database, work: HistoryWork) -> None:
        try:
            TableHistory(database=database, table_uuid=table).take(work)
            answers[work] = "taken"
        except HistoryFencedError:
            answers[work] = "refused"

    takers = [threading.Thread(target=take, args=pair) for pair in ((catalog_pool, HistoryWork.REFS), (maintenance_database, HistoryWork.RECLAIM))]
    with psycopg.connect(postgres_database.url) as holder:
        holder.execute("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %s FOR UPDATE", (table,))
        for taker in takers:
            taker.start()
        _until_waiting_on_a_lock(postgres_database, 2, unless=lambda: len(answers) == len(takers))
        holder.rollback()
        for taker in takers:
            taker.join(timeout=20)

    assert sorted(answers.values()) == ["refused", "taken"]
    assert len(seeding.history_holds(postgres_database.url, table)) == 1


def _until_waiting_on_a_lock(database: PostgresDatabase, count: int, *, unless: Callable[[], bool]) -> None:
    """Return once ``count`` sessions wait on a lock, or as soon as ``unless`` holds (each take answered without waiting),
    or fail after 20 s."""
    deadline = time.monotonic() + 20
    with psycopg.connect(database.url, autocommit=True) as watcher:
        while time.monotonic() < deadline:
            row = watcher.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'").fetchone()
            if (row is not None and row[0] == count) or unless():
                return
            time.sleep(0.05)
    pytest.fail(f"{count} takes never waited on a lock together")


def test_a_holder_that_stopped_renewing_fences_the_table_for_one_hold_at_most_on_the_databases_clock(
    table: str, postgres_database: PostgresDatabase, catalog_pool: Database, maintenance_database: Database
) -> None:
    """A reclaim whose replica stopped renews nothing: its take holds the history for :data:`HOLD`, fifteen minutes, as
    the database's clock stamps it, and once that clock has passed its end a ref write is admitted and the lapsed hold is
    gone."""
    TableHistory(database=maintenance_database, table_uuid=table).take(HistoryWork.RECLAIM)
    held = seeding.history_holds(postgres_database.url, table)
    with psycopg.connect(postgres_database.url, autocommit=True) as connection:
        # The database's clock moved one hold on: the take's stamps moved one hold back.
        connection.execute("UPDATE rask.history_holds SET taken_at = taken_at - %s, expires_at = expires_at - %s WHERE table_uuid = %s", (HOLD, HOLD, table))

    TableHistory(database=catalog_pool, table_uuid=table).take(HistoryWork.REFS)

    assert (held, HOLD) == ([(HistoryWork.RECLAIM, timedelta(minutes=15))], timedelta(minutes=15))
    assert seeding.history_holds(postgres_database.url, table) == [(HistoryWork.REFS, HOLD)]
