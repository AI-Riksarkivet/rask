"""A ref's commit turn is a row of the catalog's database, so one commit holds it whichever replica asked.

Each replica here is a pool of its own. A race is staged by holding a lock until the server shows the replica's session
waiting on it, and a turn lapses by the database's clock, which alone judges it.
"""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

import psycopg
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import literal
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import COMMIT_TURN_THREAD_WAITERS
from catalog.services import commit_turns
from catalog.services.commit_turns import CommitTurnBusyError, TableTurns, Writer
from lakehouse.database import SCHEMA
from tests import seeding
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.exported_points import Exported
from tests.postgres_fixtures import OpenedPool, opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


_A, _B = "rask-catalog-replica-a", "rask-catalog-replica-b"


@pytest.fixture
def table(postgres_database: PostgresDatabase) -> str:
    """A live table's row, which its turns hang from."""
    table_uuid = str(uuid.uuid4())
    seeding.put_table(postgres_database.url, table_uuid, name="wh$db$t", location=f"file:///wh/db/t-{table_uuid}")
    return table_uuid


@pytest.fixture
def replicas(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path: Path
) -> Iterator[tuple[OpenedPool, OpenedPool]]:
    """Two replicas of the catalog on the test's database. `A` has two connections: its watch reads on one while a thread
    past the seats reads on the other."""
    with (
        opened_pool(postgres, postgres_database, tmp_path / "a", catalog_credential, role=ROLES.catalog, application_name=_A, pool_size=2) as a,
        opened_pool(postgres, postgres_database, tmp_path / "b", catalog_credential, role=ROLES.catalog, application_name=_B) as b,
    ):
        yield a, b


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict[object, int | float]]:
    """How many waits for a turn were recorded so far, by how each ended."""
    exported = Exported()
    monkeypatch.setattr(commit_turns, "_wait_duration", exported.meter.create_histogram("catalog.commit_turn.wait.duration"))
    return lambda: {point["lance.catalog.outcome"]: count for point, count in exported.points("catalog.commit_turn.wait.duration")}


def _in_a_thread[R](call: Callable[[], R], *, done: threading.Semaphore | None = None) -> tuple[threading.Thread, list[R | BaseException]]:
    """Start `call` on a thread, and return the thread and the list its answer or error lands in. `done` is released then."""
    outcome: list[R | BaseException] = []

    def run() -> None:
        try:
            outcome.append(call())
        except BaseException as exc:  # noqa: BLE001 — the outcome is the claim
            outcome.append(exc)
        if done is not None:
            done.release()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _holder(database: PostgresDatabase, table_uuid: str) -> tuple[str, float] | None:
    """The token of the ref's turn and the seconds it was taken for, read as the server's superuser."""
    with psycopg.connect(database.url) as superuser:
        row = superuser.execute(
            f"SELECT token, extract(epoch FROM expires_at - taken_at) FROM {SCHEMA}.commit_turns WHERE table_uuid = %s AND ref = ''",  # noqa: S608 — the schema is a constant
            (table_uuid,),
        ).fetchone()
    return None if row is None else (row[0], float(row[1]))


def test_a_take_beaten_by_another_replica_waits_out_that_turn_and_holds_the_next(
    replicas: tuple[OpenedPool, OpenedPool], postgres_database: PostgresDatabase, table: str, waits: Callable[[], dict[object, int | float]]
) -> None:
    """A's upsert waits on B's locked row, then finds B's turn live and takes nothing. A holds the next turn only after B
    releases its own. A take is recorded as one wait, however often it looked."""
    a, b = (TableTurns(database=replica.database, table_uuid=table) for replica in replicas)
    held_by_b = b.take(None)
    with psycopg.connect(postgres_database.url) as row_lock, psycopg.connect(postgres_database.url, application_name="test-table-lock") as table_lock:
        row_lock.execute(f"SELECT 1 FROM {SCHEMA}.commit_turns WHERE table_uuid = %s FOR UPDATE", (table,))  # noqa: S608 — the schema is a constant
        taking, taken = _in_a_thread(lambda: a.take(None))
        until_waiting_on_a_lock(postgres_database, 1, application=_A)
        # Queued behind A's upsert: whatever A reads next waits here, so the server shows whether A read again.
        locking, _ = _in_a_thread(lambda: table_lock.execute(f"LOCK TABLE {SCHEMA}.commit_turns IN ACCESS EXCLUSIVE MODE"))
        until_waiting_on_a_lock(postgres_database, 1, application="test-table-lock")
        row_lock.rollback()
        locking.join(timeout=20)
        until_waiting_on_a_lock(postgres_database, 1, application=_A, event="relation", unless=lambda: bool(taken))
        assert taken == [], f"A's take answered {taken} while B held the turn"
        releasing, released = _in_a_thread(lambda: b.release(None, held_by_b))
        until_waiting_on_a_lock(postgres_database, 1, application=_B, event="relation")
        table_lock.commit()
    for thread in (releasing, taking):
        thread.join(timeout=40)

    assert (released, len(taken), _holder(postgres_database, table)) == ([None], 1, (taken[0], commit_turns.HOLD.total_seconds()))
    assert waits() == {"free": 1, "waited": 1}


def test_a_writer_handed_its_turn_by_another_replica_finds_it_kept(replicas: tuple[OpenedPool, OpenedPool], table: str) -> None:
    """B hands a stock writer the turn and the writer retries through A, which must find it kept under the writer's token and
    no other, or the writer could not finalize."""
    (replica_a, _), (a, b) = replicas, (TableTurns(database=replica.database, table_uuid=table) for replica in replicas)
    writer = Writer(caller="dex~alice", transaction=str(uuid.uuid4()))
    b.hand(None, writer)

    def kept(token: str) -> bool:
        return replica_a.loop.start_task_soon(partial(a.wait_doors_in_loop, None, mine=token)).result(timeout=20)

    found = (kept(writer.token), kept(Writer(caller="dex~bob", transaction=writer.transaction).token))
    b.release(None, writer.token)

    assert (found, kept(writer.token)) == ((True, False), False)


def test_a_holder_that_never_releases_stalls_the_ref_for_its_hold_on_the_databases_clock(
    replicas: tuple[OpenedPool, OpenedPool], postgres_database: PostgresDatabase, table: str
) -> None:
    """A holder that crashed stalls the ref's writers for `HOLD` at most: the next take overwrites its row, with no sweep. The
    take here is one that never waits, so a turn not judged lapsed would be refused at once."""
    a, b = (TableTurns(database=replica.database, table_uuid=table) for replica in replicas)
    abandoned = b.take(None)
    taken_for = _holder(postgres_database, table)
    with psycopg.connect(postgres_database.url) as superuser:
        superuser.execute(
            f"UPDATE {SCHEMA}.commit_turns SET taken_at = taken_at - %s, expires_at = expires_at - %s WHERE table_uuid = %s",  # noqa: S608 — the schema is a constant
            (commit_turns.HOLD, commit_turns.HOLD, table),
        )

    writer = Writer(caller="dex~alice", transaction=str(uuid.uuid4()))
    a.hand(None, writer)

    assert (taken_for, _holder(postgres_database, table)) == (
        (abandoned, commit_turns.HOLD.total_seconds()),
        (writer.token, commit_turns.HOLD.total_seconds()),
    )


def test_a_wait_past_the_seats_is_refused_and_waiters_in_the_loop_are_not(
    replicas: tuple[OpenedPool, OpenedPool],
    postgres_database: PostgresDatabase,
    table: str,
    waits: Callable[[], dict[object, int | float]],
    spans: InMemorySpanExporter,
) -> None:
    """A waiting thread holds one of the request threads, so only `COMMIT_TURN_THREAD_WAITERS` may wait at once. A door that
    awaits in the event loop holds no thread, so any number of those may wait.

    All of them share one watch, whose reads are one trace of its own: under a waiter's they would tell of one waiter alone,
    and each as a trace would bury the requests."""
    (replica_a, _), (a, b) = replicas, (TableTurns(database=replica.database, table_uuid=table) for replica in replicas)
    held_by_b = b.take(None)
    answered = threading.Semaphore(0)
    with psycopg.connect(postgres_database.url) as table_lock:
        table_lock.execute(f"LOCK TABLE {SCHEMA}.commit_turns IN ACCESS EXCLUSIVE MODE")  # noqa: S608 — the schema is a constant
        threads = [_in_a_thread(lambda: a.wait(None), done=answered) for _ in range(COMMIT_TURN_THREAD_WAITERS + 1)]
        # The seated threads' watch reads the row, and the thread past the seats reads it itself: both wait on the lock,
        # so every thread has taken its seat or found none.
        until_waiting_on_a_lock(postgres_database, 2, application=_A)
        in_the_loop = [replica_a.loop.start_task_soon(a.wait_in_loop, None) for _ in range(8)]
    # The seated threads wait while B holds the turn, so the first to answer is the one past the seats, read held.
    assert answered.acquire(timeout=20), "no thread answered once the lock went"
    first = [outcome[0] for _, outcome in threads if outcome]
    # Twice, A's watch reads the row while the test holds it: the second read began after every waiter in the loop had
    # joined, and was answered held, so a waiter that returned on a held answer would be done before the release.
    for _ in range(2):
        with psycopg.connect(postgres_database.url) as table_lock:
            table_lock.execute(f"LOCK TABLE {SCHEMA}.commit_turns IN ACCESS EXCLUSIVE MODE")  # noqa: S608 — the schema is a constant
            until_waiting_on_a_lock(postgres_database, 1, application=_A)
    loop_waiters_done_before_the_release = [future.done() for future in in_the_loop]
    b.release(None, held_by_b)
    for thread, _ in threads:
        thread.join(timeout=40)
    waited_in_the_loop = [future.result(timeout=40) for future in in_the_loop]

    seated = [outcome for _, outcome in threads if outcome and outcome[0] is None]
    assert ([type(answer) for answer in first], len(seated), loop_waiters_done_before_the_release, waited_in_the_loop) == (
        [CommitTurnBusyError],
        COMMIT_TURN_THREAD_WAITERS,
        [False] * 8,
        [False] * 8,
    )
    assert waits() == {"free": 1, "waited": COMMIT_TURN_THREAD_WAITERS + 8, "busy": 1}
    # The watch ends once its last waiter has left, which may be after that waiter answered.
    deadline = time.monotonic() + 20
    while not (watches := [span for span in spans.get_finished_spans() if span.name == "catalog.commit_turn.watch"]) and time.monotonic() < deadline:
        time.sleep(0.01)
    selects = [span for span in spans.get_finished_spans() if span.name.startswith("SELECT")]
    reads = [span for span in selects if "commit_turns" in str((span.attributes or {}).get("db.statement"))]
    in_the_watch = [span for span in reads if span.parent is not None and span.parent.span_id in {watch.context.span_id for watch in watches}]
    # The one read outside the watch is that of the thread past the seats.
    assert ([watch.parent for watch in watches], len(in_the_watch) >= 4, len(reads) - len(in_the_watch)) == ([None], True, 1)


async def _one(session: AsyncSession) -> int:
    return (await session.exec(select(literal(1)))).one()


def test_a_waiter_on_a_node_up_past_two_to_the_24_seconds_serves_its_loop_and_ends_at_its_deadline(
    replicas: tuple[OpenedPool, OpenedPool],
    postgres_database: PostgresDatabase,
    table: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: Callable[[], dict[object, int | float]],
) -> None:
    """`monotonic` counts from the node's boot, and past 2**24 s (about 194 days) adding a nanosecond to a reading leaves it
    unchanged. The waiter must still return at its deadline, and the pool's loop must answer another read meanwhile."""
    real = time.monotonic
    monkeypatch.setattr(commit_turns, "monotonic", lambda: real() + 20_000_000)
    (replica_a, _), (a, b) = replicas, (TableTurns(database=replica.database, table_uuid=table) for replica in replicas)
    held_by_b = b.take(None)
    began = commit_turns.monotonic()
    waiter, outcome = _in_a_thread(lambda: a.wait(None, until=commit_turns.monotonic() + 0.5))
    served_while_it_waited = replica_a.database.read_blocking(_one) == 1 and waiter.is_alive()
    waiter.join(timeout=10)
    waited = commit_turns.monotonic() - began

    assert (outcome, served_while_it_waited, 0.45 < waited < 2, _holder(postgres_database, table)) == ([None], True, True, (held_by_b, 30.0)), waited
    assert waits() == {"free": 1, "outlasted": 1}


@pytest.mark.parametrize(
    ("attempt", "least", "most"),
    [
        pytest.param(0, 0.02, 0.03, id="below-the-cap"),
        pytest.param(10_000, 0.25, 0.375, id="far-past-every-doubling"),
    ],
)
def test_backoff_doubles_from_its_first_wait_up_to_its_cap_with_half_again_at_most(attempt: int, least: float, most: float) -> None:
    assert least <= commit_turns.backoff(attempt, first=0.02, cap=0.25) <= most
