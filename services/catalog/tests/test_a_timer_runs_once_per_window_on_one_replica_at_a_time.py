"""A fixed timer's work runs once per window, and on one replica at a time, however many replicas run its loop.

Each replica's loop takes the timer's session lock on the catalog's database and claims the window in the timer's row
(`catalog.services.timer_windows`). Two :class:`Timer` objects on one pool stand for two replicas: each lock is taken on
a login of its own, as two pods' are, and the pool is of ONE connection, so a lock held across work that took a pooled
connection would starve the other replica's read and fail it. A test waits for a window exactly as long as the timer's
own turn says the next one is away.
"""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from time import monotonic

import psycopg
import pytest
import pytest_asyncio
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader, NumberDataPoint
from psycopg import sql

from catalog.services import timer_windows
from catalog.services.timer_windows import Outcome, Timer, Turn
from lakehouse.database import Database, open_database
from tests.database_credentials import IssuedCredential
from tests.postgres_fixtures import pool_settings
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


PERIOD = 0.3


@pytest_asyncio.fixture
async def pool(postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path: Path) -> AsyncIterator[Database]:
    """The catalog's pool of ONE connection on this test's database, opened on the test's loop as a replica's is on its own."""
    database = open_database(
        pool_settings(postgres, postgres_database, tmp_path / "credential", catalog_credential, role=ROLES.catalog), application_name="catalog-timers"
    )
    try:
        yield database
    finally:
        await database.dispose()


def _replica(database: Database, ran: list[str], *, name: str = "relay", holder: str, period: float = PERIOD, held: bool = False, fails: bool = False) -> Timer:
    async def work() -> None:
        ran.append(holder)
        if fails:
            raise OSError("the tick's store did not answer")

    return Timer(name, period=period, work=work, database=database, held=lambda: held, holder=holder)


async def _next_window(timer: Timer, after: Turn) -> Turn:
    """The timer's first turn in a window that began after ``after``'s: the loop's own waiting, bounded.

    A wait is measured on the monotonic clock and a window on the database's, so a turn taken exactly when the wait ends
    can still find the old window; the loop then waits what that turn says, as this does. A window of another length
    can begin before ``after``'s and hold it, and that window is served.
    """
    deadline = monotonic() + 10
    turn = after
    while monotonic() < deadline:
        await asyncio.sleep(turn.wait)
        turn = await timer.turn()
        if turn.window is not None and after.window is not None and turn.window > after.window:
            return turn
    raise AssertionError(f"no new window within the deadline: {turn}")


@pytest.mark.asyncio
async def test_two_replicas_of_one_timer_run_each_window_once(pool: Database) -> None:
    ran: list[str] = []
    one, two = _replica(pool, ran, holder="pod-1"), _replica(pool, ran, holder="pod-2")
    runs_of: Counter[str] = Counter()
    for _ in range(4):
        turns = await asyncio.gather(one.turn(), two.turn(), one.turn(), two.turn())
        for turn in turns:
            if turn.outcome is Outcome.RAN:
                assert turn.window is not None
                runs_of[turn.window.isoformat()] += 1
        await asyncio.sleep(max(turn.wait for turn in turns))

    assert len(runs_of) >= 3, "the windows went by unclaimed"
    assert set(runs_of.values()) == {1}, f"a window's work ran more than once: {runs_of}"
    assert len(ran) == len(runs_of)


def _gauge(reader: InMemoryMetricReader) -> float:
    data = reader.get_metrics_data()
    assert data is not None
    (point,) = [point for point in data.resource_metrics[0].scope_metrics[0].metrics[0].data.data_points if isinstance(point, NumberDataPoint)]
    return float(point.value)


@pytest.mark.asyncio
async def test_a_replica_whose_work_runs_holds_every_other_replica_off_until_it_ends(
    pool: Database, postgres_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is the database's, held on a login of the holder's own across its work: the next window finds it held and
    runs nothing, and the first turn after the work ended runs the window it is in. A turn held off reports the window the
    row last recorded, so a tick that never ends ages its timer into the stopped alert."""
    reader = InMemoryMetricReader()
    monkeypatch.setattr(timer_windows, "_last_claimed", MeterProvider(metric_readers=[reader]).get_meter("lance.timers").create_gauge("timer.last_claimed"))
    ran: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def long_work() -> None:
        ran.append("pod-1")
        started.set()
        await release.wait()

    one = Timer("relay", period=PERIOD, work=long_work, database=pool, holder="pod-1")
    two = _replica(pool, ran, holder="pod-2")
    running = asyncio.create_task(one.turn())
    await asyncio.wait_for(started.wait(), timeout=10)
    # The window the holder claimed, as its row records it before its work starts: a turn of the other replica's would be
    # no anchor, since one the database did not answer under load names no window.
    with psycopg.connect(postgres_database.url) as connection:
        claimed = connection.execute("SELECT window_start FROM rask.timer_windows WHERE timer = 'relay'").fetchone()
    assert claimed is not None
    held_off = await _next_window(two, Turn(outcome=Outcome.RAN, window=claimed[0], wait=0))
    served_while_held = _gauge(reader)

    release.set()
    ended = await running
    after = await two.turn()

    assert (held_off.outcome, ran[:1]) == (Outcome.ELSEWHERE, ["pod-1"]), "a second replica ran the timer's work while the first's ran"
    assert (ended.outcome, after.outcome, ran) == (Outcome.RAN, Outcome.RAN, ["pod-1", "pod-2"])
    assert ended.window is not None
    assert served_while_held == ended.window.timestamp()


@pytest.mark.asyncio
async def test_work_whose_lock_the_server_ended_is_cancelled_and_another_replica_runs(pool: Database, postgres_database: PostgresDatabase) -> None:
    """A lock ends with its session, and the server may end a session under a running tick (an operator's terminate, a
    failover): the holder cancels its work rather than run beside the replica that takes the lock next."""
    cancelled, started = asyncio.Event(), asyncio.Event()

    async def long_work() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    running = asyncio.create_task(Timer("relay", period=PERIOD, work=long_work, database=pool, holder="pod-1").turn())
    await asyncio.wait_for(started.wait(), timeout=10)
    with psycopg.connect(postgres_database.url, autocommit=True) as connection:
        connection.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = 'catalog-timers-lock'")
    ended = await asyncio.wait_for(running, timeout=10)
    ran: list[str] = []
    after = await _next_window(_replica(pool, ran, holder="pod-2"), ended)

    assert (ended.outcome, cancelled.is_set()) == (Outcome.FAILED, True)
    assert (after.outcome, ran) == (Outcome.RAN, ["pod-2"])


@pytest.mark.asyncio
async def test_a_servers_idle_session_limit_leaves_a_held_lock_standing(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path: Path
) -> None:
    """The lock's login sits idle between the holder's asks while its work runs; a limit a platform puts on idle sessions
    would end it, and with it the lock, under every tick longer than the limit."""
    with psycopg.connect(postgres_database.url, autocommit=True) as connection:
        connection.execute(sql.SQL("ALTER DATABASE {} SET idle_session_timeout = '200ms'").format(sql.Identifier(postgres_database.name)))
    database = open_database(
        pool_settings(postgres, postgres_database, tmp_path / "credential", catalog_credential, role=ROLES.catalog), application_name="catalog-timers"
    )

    async def work() -> None:
        await asyncio.sleep(1.0)

    try:
        turn = await Timer("relay", period=PERIOD, work=work, database=database, holder="pod-1").turn()
    finally:
        await database.dispose()

    assert turn.outcome is Outcome.RAN


@pytest.mark.parametrize(
    ("second", "dropped"),
    [
        pytest.param("pod-2", ["pod-2"], id="another-replica-drops-what-only-the-claimer-knows"),
        pytest.param("pod-1", [], id="the-claimer-turning-again-in-its-window-keeps-what-its-tick-measured"),
    ],
)
@pytest.mark.asyncio
async def test_a_turn_in_a_claimed_window_runs_nothing_and_only_another_replica_drops_its_reading(pool: Database, second: str, dropped: list[str]) -> None:
    ran: list[str] = []
    told: list[str] = []
    first = await _replica(pool, ran, holder="pod-1", period=600).turn()

    async def work() -> None:
        ran.append(second)

    turn = await Timer("relay", period=600, work=work, database=pool, elsewhere=lambda: told.append(second), holder=second).turn()

    assert (first.outcome, turn.outcome, ran, told) == (Outcome.RAN, Outcome.ELSEWHERE, ["pod-1"], dropped)
    assert 0 < turn.wait <= 600


@pytest.mark.asyncio
async def test_a_held_timer_claims_nothing_and_runs_nothing(pool: Database, postgres_database: PostgresDatabase) -> None:
    ran: list[str] = []

    turn = await _replica(pool, ran, holder="pod-1", held=True).turn()

    assert (turn.outcome, ran) == (Outcome.HELD, [])
    with psycopg.connect(postgres_database.url) as connection:
        assert connection.execute("SELECT count(*) FROM rask.timer_windows").fetchone() == (0,)


@pytest.mark.asyncio
async def test_work_that_fails_keeps_the_timer_and_runs_again_next_window(pool: Database) -> None:
    ran: list[str] = []
    timer = _replica(pool, ran, holder="pod-1", fails=True)

    failed = await timer.turn()
    again = await _next_window(timer, failed)

    assert (failed.outcome, again.outcome, ran) == (Outcome.FAILED, Outcome.FAILED, ["pod-1", "pod-1"])


@pytest.mark.asyncio
async def test_each_run_of_a_timers_work_is_timed_by_timer_and_by_how_it_ended(pool: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn that ran no work (another replica's window) records no time: the histogram's count is the work's runs."""
    reader = InMemoryMetricReader()
    histogram = MeterProvider(metric_readers=[reader]).get_meter("lance.timers").create_histogram("timer.work.duration", unit="s")
    monkeypatch.setattr(timer_windows, "_work_duration", histogram)
    ran: list[str] = []

    outcomes = [
        (await _replica(pool, ran, name="relay", holder="pod-1", period=600).turn()).outcome,
        (await _replica(pool, ran, name="relay", holder="pod-2", period=600).turn()).outcome,
        (await _replica(pool, ran, name="reclaim", holder="pod-1", period=600, fails=True).turn()).outcome,
    ]

    assert outcomes == [Outcome.RAN, Outcome.ELSEWHERE, Outcome.FAILED]
    data = reader.get_metrics_data()
    assert data is not None
    timed = {
        (str((point.attributes or {})["timer"]), str((point.attributes or {})["outcome"])): point.count
        for point in data.resource_metrics[0].scope_metrics[0].metrics[0].data.data_points
        if isinstance(point, HistogramDataPoint)
    }
    assert timed == {("relay", "ran"): 1, ("reclaim", "failed"): 1}


@pytest.mark.asyncio
async def test_a_period_changed_in_git_is_due_at_its_own_next_window(pool: Database) -> None:
    """The row names its window by when it began, so a claim made under another period is judged on the database's
    clock, never on a count of windows of another length."""
    ran: list[str] = []
    short = await _replica(pool, ran, holder="pod-1", period=0.2).turn()
    assert short.outcome is Outcome.RAN

    turn = await _next_window(_replica(pool, ran, holder="pod-1", period=0.4), short)

    assert turn.outcome is Outcome.RAN


@pytest.mark.asyncio
async def test_a_window_the_database_will_not_read_runs_nothing_and_is_read_again_within_the_period(
    pool: Database, postgres_database: PostgresDatabase
) -> None:
    ran: list[str] = []
    with psycopg.connect(postgres_database.url, autocommit=True) as connection:
        connection.execute(sql.SQL("REVOKE SELECT ON rask.timer_windows FROM {}").format(sql.Identifier(ROLES.catalog)))

    turn = await _replica(pool, ran, holder="pod-1", period=600).turn()

    assert (turn.outcome, ran) == (Outcome.UNREAD, [])
    assert 0 < turn.wait < 600


@pytest.mark.asyncio
async def test_the_loop_takes_turn_after_turn_until_it_is_cancelled(pool: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every outcome's series of the turn counter exists from the loop's start, the ones that never happen at 0: an
    alert reads a counter's increase, and a series born at a timer's first failed turn would show none."""
    reader = InMemoryMetricReader()
    monkeypatch.setattr(timer_windows, "_turns", MeterProvider(metric_readers=[reader]).get_meter("lance.timers").create_counter("timer.turns"))
    ran: list[str] = []
    fourth_run = asyncio.Event()

    async def work() -> None:
        ran.append("pod-1")
        if len(ran) == 4:
            fourth_run.set()

    loop = asyncio.create_task(Timer("relay", period=0.1, work=work, database=pool, holder="pod-1").run())
    # A turn is counted once its work has returned, so the fourth run starting is the loop's own sign that three turns
    # ended and were counted.
    await asyncio.wait_for(fourth_run.wait(), timeout=30)
    still_turning = not loop.done()
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)

    assert (still_turning, loop.cancelled()) == (True, True)
    data = reader.get_metrics_data()
    assert data is not None
    turns = {
        str((point.attributes or {})["outcome"]): int(point.value)
        for point in data.resource_metrics[0].scope_metrics[0].metrics[0].data.data_points
        if isinstance(point, NumberDataPoint)
    }
    # A turn taken as its wait ends can still find the window this replica ran, which counts as claimed before the
    # turn: `elsewhere` is there from the start and may have risen.
    assert set(turns) == {"ran", "failed", "elsewhere", "held", "unread"}
    assert {outcome: turns[outcome] for outcome in ("failed", "held", "unread")} == {"failed": 0, "held": 0, "unread": 0}
    assert turns["ran"] >= 3


@pytest.mark.asyncio
async def test_a_window_dated_more_than_a_period_past_the_databases_clock_is_claimed_over(pool: Database, postgres_database: PostgresDatabase) -> None:
    """A row ahead of the database's own time was claimed on a clock that has since gone back (a failover to a server
    whose clock lags): honoured, it would hold every replica off until the time passed it."""
    ran: list[str] = []
    with psycopg.connect(postgres_database.url, autocommit=True) as connection:
        connection.execute(
            "INSERT INTO rask.timer_windows (timer, window_start, claimed_by, claimed_at) VALUES ('relay', now() + interval '1 day', 'pod-0', now())"
        )

    turn = await _replica(pool, ran, holder="pod-1", period=600).turn()

    assert (turn.outcome, ran) == (Outcome.RAN, ["pod-1"])
