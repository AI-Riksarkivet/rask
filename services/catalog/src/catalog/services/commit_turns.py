"""Which commit a table's ref takes next once a commit has lost its race to other writers ([[LH-259]], ADR 0186).

THE CATALOG FINALIZES EXACTLY THE VERSION A COMMIT FOLLOWS. Under managed versioning every version of a table is a
put-if-not-exists of the version after the one its writer planned or staged on (``lance_docs/ns_catalog/spec.yaml``
CreateTableVersion), so a writer that commits more often than another plans and finalizes wins every version, and the
slower one plans again until its attempts run out. Measured against a real ``dir`` root with the catalog's ``/insert``
appending in a tight loop: all ten plans of a ``cast(NULL)`` add lost in 6 of 6 rounds, an update and a delete answered
409 after ten, and a stock writer committing through ``version/create`` landed 0 appends beside 639. A schema change is
the sharpest case, since Lance cannot rebase a ``Merge`` over an Append (``lance_docs/lance/format/table/transaction.md``
§ Merge Compatibility) and answers it by making schema changes while no other write happens
(``lance_docs/lance/guide/data_evolution.md``).

A TURN IS ONE REF'S, FOR ONE COMMIT. A catalog door's commit that lost its race takes the turn of the ref it commits on
and holds it for its remaining attempts (:meth:`TableTurns.held`); a stock writer that lost its race is handed the ref's
turn (:meth:`TableTurns.hand`) under its verified caller and its transaction's uuid, which pylance keeps when it stages the
commit again on the version that won (measured on pylance 13.0.0), so its retry finalizes next. Every other finalize of
that ref waits while a turn is held (:meth:`TableTurns.wait`), so the holder meets only the writers already past their
wait. A writer waits rather than being refused: measured on pylance 13.0.0, a stock writer whose finalize answered 409 with
no version at its target failed its commit as of unknown outcome.

A HANDED TURN HOLDS THE CATALOG'S OWN WRITERS, NOT A STOCK WRITER'S PEERS. The catalog's doors and its ``/insert`` commit
in-process, far faster than a stock writer's round trip, so they wait out a turn handed to one; other stock writers race it
as Lance's own backoff spreads them (:meth:`TableTurns.wait_doors_in_loop`). Measured 2026-10-31 with 16 stock writers on
one table at the estate's round trip: waiting on each other's handed turns they landed 4 of 32 appends, racing them 10 of
32, as many as with no turn. A handed turn that lapses unused simply lapses, and nothing is held against the identity of
its writer, which a pipeline's workers share.

A TURN IS ONE ROW of ``rask.commit_turns`` (revision 0040, ADR 0230 §4), keyed by the table's uuid (ADR 0173 §8) and the
ref, under the table's row in ``rask.governed_objects``, so the table's ending deletes its turns. The database picks the
winner: a take is one upsert that overwrites only a turn lapsed on the database's clock (``clock_timestamp()``), so of
two takers at once the second finds the first's turn live, and a lapsed turn is overwritten by the next take rather than
swept. A turn lapses at the hold its take named, so a holder that crashed, or a writer that never retried, stalls the
ref's writers for at most that long; and a waiter waits :data:`HOLD` at most in all, however many commits take the turn
one after another, then races as it would with no turn.

A REF'S WAITERS IN ONE PROCESS SHARE ONE WATCH of its row (:class:`_Watch`), on the loop the catalog's pool runs on: the
first waiter starts it, it reads the row in a short read-only transaction of its own and sleeps between reads, 20 ms at
first doubling to 250 ms and never past the turn's own end, and every waiter of the ref is answered by the same reads, so
a waiter costs the same however many wait and holds no pooled connection while it sleeps. Read per waiter, the reads and
the catalog's CPU grew with the waiters: measured on the estate 2026-10-31, with the turn kept as a record on the object
store, 53 writers waiting on one held turn pegged the
catalog's 1-CPU limit, and a describe of another table slowed from 0.07 s to 1-2 s. The process's own take, hand and
release wake the watch at once; another replica's are seen at its next read. A waiter takes an answer read after it
joined, or one begun at most :data:`_SHARED_READ_SECONDS` before; one that joins after the process's own last write of the
turn takes none begun before that write, while a waiter already joined at the write may take the read then in flight,
begun before it. Only waiting takes the watch's answers: whether the row keeps a writer's own turn, which decides its release, is
read from the database once the wait ends, and a take is its upsert.

A WAITER HOLDS NO REQUEST THREAD WHERE IT CAN AVOID IT. A door that awaits :meth:`TableTurns.wait_in_loop` holds none while
it waits. One that waits from a thread (:meth:`TableTurns.wait`) parks its thread on the pool's loop in one of
:data:`catalog.core.config.COMMIT_TURN_THREAD_WAITERS` seats of that pool, and a thread that finds every seat taken reads the row once and is refused
when the turn is held, as a bulkhead refuses.

A database that does not answer refuses the commit before it lands (``ServiceUnavailableError``, 503 code 17); a release
never raises, and a turn it cannot end lapses. Every method of :class:`TableTurns` but the two ``*_in_loop`` waits is
BLOCKING IO; callers threadpool it.
"""

import asyncio
import contextlib
import contextvars
import logging
import random
import threading
import uuid as uuids
import weakref
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from typing import Final

import psycopg
from pydantic import BaseModel, ConfigDict, SkipValidation
from pydantic import Field as Validated
from sqlalchemy import Column, ColumnElement, DateTime, ForeignKey, Text, Uuid, extract, func, literal
from sqlalchemy import exc as sa_exc
from sqlalchemy import select as sa_select
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field, SQLModel, col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.config import COMMIT_TURN_THREAD_WAITERS
from lakehouse.database import SCHEMA, Database


__all__ = [
    "HOLD",
    "CommitTurnBusyError",
    "CommitTurnRow",
    "Holder",
    "TableTurns",
    "Writer",
    "backoff",
]


log = logging.getLogger(__name__)

#: How long a turn is held: a catalog door's commit holds it for its remaining attempts and releases it at the end, and a
#: stock writer is handed it for its retries. Lance's own commit retries give up after 30 s (``DEFAULT_COMMIT_RETRY_TIMEOUT``,
#: ``rust/lance/src/io/commit.rs:88`` at v13.0.0), and each follows its conflict by a random 0 to 3 slots of 1.1 times the
#: first attempt's duration, then 0 to 7 (``SlotBackoff``, ``rust/lance-core/src/utils/backoff.rs``), so only this budget
#: covers every retry a writer makes: measured on the estate 2026-10-31, a stock writer's retries came 6.2, 6.7 and 11.7 s
#: after its 409s, and a turn held 5 s lapsed before each.
HOLD: Final = timedelta(seconds=30)

#: Each pool's seats a thread waits for a turn in (:data:`catalog.core.config.COMMIT_TURN_THREAD_WAITERS`, which the
#: catalog's settings and the chart keep below the request threads): a catalog's start opens its pool, so its seats are
#: that start's and end with it.
_THREAD_WAITER_SEATS: Final[weakref.WeakKeyDictionary[Database, threading.BoundedSemaphore]] = weakref.WeakKeyDictionary()
_SEATS_MADE: Final = threading.Lock()


def _seats(database: Database) -> threading.BoundedSemaphore:
    """The seats ``database``'s threads wait for a turn in, made on first use."""
    with _SEATS_MADE:
        if (seats := _THREAD_WAITER_SEATS.get(database)) is None:
            seats = _THREAD_WAITER_SEATS[database] = threading.BoundedSemaphore(COMMIT_TURN_THREAD_WAITERS)
        return seats


#: How long a ref's watch sleeps between two reads of its row (:func:`backoff`): 20 ms at first, so a turn of one quick
#: commit hands over at once, doubling to 250 ms, so a watch waiting out a whole hold reads the row about 130 times
#: rather than 1,500.
_POLL_SECONDS: Final = 0.02
_POLL_CAP_SECONDS: Final = 0.25

#: How old a read of a ref's row a waiter joining its watch takes rather than asking for another.
_SHARED_READ_SECONDS: Final = 0.1

#: The most doublings :func:`backoff` makes: far past any cap a caller names, and far below a float's 2**1024.
_MAX_DOUBLINGS: Final = 64

#: The ref a table's main is kept under: Lance records main as no branch.
_MAIN: Final = ""


def _ref_key(ref: str | None) -> str:
    """The key a ref's row is kept under: its branch, or :data:`_MAIN` for main, which Lance records as no branch."""
    return _MAIN if ref is None else ref


#: The server's answer to a turn whose table's row is gone.
_NO_TABLE_ROW: Final = "23503"
#: The server's answer to a transaction it ended to break a deadlock: a take racing its table's ending.
_DEADLOCK: Final = "40P01"


def backoff(attempt: int, *, first: float, cap: float) -> float:
    """The seconds to wait before attempt ``attempt + 1`` (counted from 0): ``first``, doubled each attempt up to ``cap``,
    with up to half of it again at random, so writers waiting on one row read or write it apart rather than in step. Any
    attempt past the one that reaches ``cap`` waits ``cap``: the exponent is bounded, since a float overflows at 2**1024."""
    wait = min(first * 2 ** min(attempt, _MAX_DOUBLINGS), cap)
    return wait + random.uniform(0, wait / 2)  # noqa: S311 — spreads racing writers, guards nothing


class Writer(BaseModel):
    """A stock writer a turn is handed to: its verified caller (``""`` with authentication off) and the uuid of the
    transaction it staged, which pylance keeps when it stages the commit again (measured on pylance 13.0.0)."""

    model_config = ConfigDict(frozen=True)

    caller: str
    transaction: str = Validated(min_length=1)

    @property
    def token(self) -> str:
        """The token its turn is held under: no other caller's commit, nor its own other commits, holds it."""
        return f"{self.caller}#{self.transaction}"


class CommitTurnBusyError(Exception):
    """A take found another commit still holding the turn at its deadline, a wait found every seat a thread waits in taken
    and the turn held, or the table's row went while the take was judged."""


class CommitTurnRow(SQLModel, table=True):
    """One ref's turn, shaped as revision 0040 creates it."""

    __tablename__ = "commit_turns"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    token: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    handed_to: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    taken_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class Holder(BaseModel):
    """The commit holding a ref's turn, as one read of its row found it."""

    model_config = ConfigDict(frozen=True)

    token: str
    #: The caller a stock writer's turn was handed to; ``None`` for a catalog door's own.
    handed_to: str | None
    #: The seconds the turn had left on the database's clock when it was read.
    left: float


def _holds(holder: Holder | None, mine: str | None, *, doors_only: bool) -> bool:
    """Whether ``holder`` is a commit but the one holding ``mine`` (a catalog door's alone where ``doors_only``)."""
    return holder is not None and holder.token != mine and not (doors_only and holder.handed_to is not None)


def _sqlstate(exc: sa_exc.DBAPIError) -> str | None:
    return exc.orig.sqlstate if isinstance(exc.orig, psycopg.Error) else None


def _live(table_uuid: uuids.UUID, ref: str) -> tuple[ColumnElement[bool], ...]:
    """The live turn of ``ref``, judged on the database's clock."""
    return (col(CommitTurnRow.table_uuid) == table_uuid, col(CommitTurnRow.ref) == ref, col(CommitTurnRow.expires_at) > func.clock_timestamp())


async def _take(session: AsyncSession, table_uuid: uuids.UUID, ref: str, *, token: str, handed_to: str | None, hold: timedelta) -> str | None:
    """Take ``ref``'s turn for ``token`` unless a live turn stands, and answer the token holding it once the statement ran:
    ``token`` when it took it or held it already, another's, or ``None`` when that turn lapsed meanwhile.

    One statement, so the database picks the winner of two takers: the upsert overwrites a turn only once it lapsed on
    the database's clock, and a taker that waited on another's row lock judges the row that one left."""
    # One reading of the clock stamps both ends of the turn, so it lasts exactly `hold`.
    clock = sa_select(func.clock_timestamp().label("at")).subquery()
    proposed = sa_select(literal(table_uuid, Uuid), literal(ref, Text), literal(token, Text), literal(handed_to, Text), clock.c.at, clock.c.at + hold)
    statement = insert(CommitTurnRow).from_select(["table_uuid", "ref", "token", "handed_to", "taken_at", "expires_at"], proposed)
    statement = statement.on_conflict_do_update(
        index_elements=[col(CommitTurnRow.table_uuid), col(CommitTurnRow.ref)],
        set_={column: statement.excluded[column] for column in ("token", "handed_to", "taken_at", "expires_at")},
        where=col(CommitTurnRow.expires_at) <= func.clock_timestamp(),
    ).returning(col(CommitTurnRow.token))
    try:
        if (taken := (await session.exec(statement)).first()) is not None:
            return taken[0]
    except sa_exc.DBAPIError as exc:
        if (state := _sqlstate(exc)) == _NO_TABLE_ROW:
            raise CommitTurnBusyError(f"table {table_uuid} ended, so no commit takes its turn") from exc
        if state == _DEADLOCK:
            raise CommitTurnBusyError(f"table {table_uuid} was being ended as its turn was taken") from exc
        raise
    return (await session.exec(select(col(CommitTurnRow.token)).where(*_live(table_uuid, ref)))).first()


async def _holder(session: AsyncSession, table_uuid: uuids.UUID, ref: str) -> Holder | None:
    left = extract("epoch", col(CommitTurnRow.expires_at) - func.clock_timestamp())
    row = (await session.exec(select(col(CommitTurnRow.token), col(CommitTurnRow.handed_to), left).where(*_live(table_uuid, ref)))).first()
    return None if row is None else Holder(token=row[0], handed_to=row[1], left=float(row[2]))


async def _keeps(session: AsyncSession, table_uuid: uuids.UUID, ref: str, *, token: str) -> bool:
    return (await session.exec(select(literal(True)).where(*_live(table_uuid, ref), col(CommitTurnRow.token) == token))).first() is not None


async def _release(session: AsyncSession, table_uuid: uuids.UUID, ref: str, *, token: str) -> bool:
    released = await session.exec(
        delete(CommitTurnRow)
        .where(col(CommitTurnRow.table_uuid) == table_uuid, col(CommitTurnRow.ref) == ref, col(CommitTurnRow.token) == token)
        .returning(col(CommitTurnRow.token))
    )
    return released.first() is not None


class _WaitOutlastedError(Exception):
    """A waiter's deadline came before the read it waits for."""


class _WatchEndedError(Exception):
    """A ref's watch ended with waiters joined, by a fault of its own rather than of a read: each of them reads again, on
    a watch started anew."""


class _Watch:
    """One ref's turn as this process reads it for every waiter of the ref, on the loop the pool runs on, so it takes no
    lock: one task reads the row while the ref has waiters, and each waiter takes the reads it may (:meth:`answer`).

    Reads are numbered from 1 as they begin, and a waiter names the first read it takes by that number, never by a time:
    ``monotonic`` counts from the node's boot, and past 2**24 s (about 194 days) a nanosecond added to a reading leaves it
    unchanged. A time judges only whether a joining waiter may share a read already begun."""

    def __init__(self, turns: TableTurns, ref: str, watches: dict[tuple[uuids.UUID, str], _Watch]) -> None:
        self._turns, self._ref, self._watches = turns, ref, watches
        #: The last answer published, the number of its read and when that read began (``monotonic``).
        self._answer: Holder | Exception | None = None
        self._answered_read = 0
        self._answered_at = float("-inf")
        #: How many reads have begun, and when the one in flight began (``None`` between reads).
        self._begun = 0
        self._reading_since: float | None = None
        #: No waiter takes a read numbered below this: the first read begun after the process's own last write of the turn.
        self._fresh_read = 1
        #: What each waiter still joined raises once the reads have ended.
        self._ended: Exception | None = None
        self._answered = asyncio.Event()
        self._poked = asyncio.Event()
        self._waiters = 0
        self._task: asyncio.Task[None] | None = None

    @property
    def _key(self) -> tuple[uuids.UUID, str]:
        return self._turns.table_uuid, self._ref

    def join(self) -> int:
        """Count one more waiter, starting the reads if none runs; the number of the first read it may take."""
        self._waiters += 1
        if self._task is None:
            # A context of its own: the reads are no request's, and open no transaction a waiter's context holds.
            self._task = asyncio.get_running_loop().create_task(self._run(), context=contextvars.Context())
        shared_from = monotonic() - _SHARED_READ_SECONDS
        if self._answered_read >= self._fresh_read and self._answered_at >= shared_from:
            return self._answered_read
        if self._reading_since is not None and self._begun >= self._fresh_read and self._reading_since >= shared_from:
            return self._begun
        self._poked.set()
        return self._begun + 1

    def leave(self) -> None:
        """Count one waiter fewer; the reads end once none is left."""
        self._waiters -= 1
        if not self._waiters:
            self._poked.set()

    def wrote(self) -> None:
        """The process wrote the ref's turn, or found it other than the watch last read it: no waiter takes a read begun
        before now, and the row is read again at once."""
        self._fresh_read = self._begun + 1
        self._poked.set()

    async def answer(self, read: int, until: float) -> tuple[Holder | None, int]:
        """The answer of read number ``read`` or of a later one, and that read's number.

        Raises:
            _WaitOutlastedError: None came by ``until`` (``monotonic``).
            _WatchEndedError: The reads ended by a fault of the watch's own before that read.
            ServiceUnavailableError: The catalog's database did not answer the read.
            InternalError: The database refused the read.
        """
        while self._answered_read < read:
            if self._ended is not None:
                raise self._ended
            try:
                async with asyncio.timeout(until - monotonic()):
                    await self._answered.wait()
            except TimeoutError as outlasted:
                # Its own deadline, told apart from a read's TimeoutError, which opening a connection can raise unmapped.
                raise _WaitOutlastedError from outlasted
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer, self._answered_read

    def _publish(self, answer: Holder | Exception | None, read: int, began: float) -> None:
        self._answer, self._answered_read, self._answered_at = answer, read, began
        answered, self._answered = self._answered, asyncio.Event()
        answered.set()

    async def _run(self) -> None:
        # Whatever ends the reads, a waiter still joined is answered: by the read's own error, or told to read again.
        ended: Exception = _WatchEndedError(f"the watch of a commit turn on table {self._turns.table_uuid} ended")
        try:
            attempt = 0
            while self._waiters:
                self._poked.clear()
                self._begun += 1
                read, began = self._begun, monotonic()
                self._reading_since = began
                try:
                    holder = await self._turns.read_holder(self._ref)
                except Exception as exc:  # noqa: BLE001 — every waiter raises it, and a waiter after them starts again
                    self._publish(exc, read, began)
                    ended = exc
                    return
                finally:
                    self._reading_since = None
                self._publish(holder, read, began)
                if not self._poked.is_set():
                    attempt = await self._pause(holder, attempt)
        except Exception as exc:  # noqa: BLE001 — its waiters read again on a watch started anew, so none waits out its hold
            log.warning("commit_turn_watch_failed", extra={"table_uuid": str(self._turns.table_uuid), "reason": f"{type(exc).__name__}: {exc}"[:300]})
            ended.__cause__ = exc
        finally:
            if self._watches.get(self._key) is self:
                del self._watches[self._key]
            self._ended = ended
            self._answered.set()

    async def _pause(self, holder: Holder | None, attempt: int) -> int:
        """Sleep until the next read: the backoff, never past the turn's end, or until the watch is poked; the attempt the
        next pause backs off by, which stops growing once the backoff reaches its cap."""
        pause = backoff(attempt, first=_POLL_SECONDS, cap=_POLL_CAP_SECONDS)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(pause if holder is None else min(pause, max(holder.left, 0.0))):
                await self._poked.wait()
        return attempt + 1 if _POLL_SECONDS * 2**attempt < _POLL_CAP_SECONDS else attempt


#: Each pool's watches, by table and ref; a pool's are touched only on the loop it runs on.
_WATCHES: Final[weakref.WeakKeyDictionary[Database, dict[tuple[uuids.UUID, str], _Watch]]] = weakref.WeakKeyDictionary()


class TableTurns(BaseModel):
    """One table's commit turns: the catalog's database they are rows of, and the table's uuid."""

    # `arbitrary_types_allowed` for `database`: a pool is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    table_uuid: uuids.UUID

    def _watch(self, ref: str) -> _Watch:
        watches = _WATCHES.setdefault(self.database, {})
        if (watch := watches.get((self.table_uuid, ref))) is None:
            watch = watches[self.table_uuid, ref] = _Watch(self, ref, watches)
        return watch

    def _wrote(self, ref: str) -> None:
        if (watch := _WATCHES.get(self.database, {}).get((self.table_uuid, ref))) is not None:
            watch.wrote()

    async def read_holder(self, ref: str) -> Holder | None:
        """The commit holding ``ref``'s turn now, read in a transaction of its own on the pool's loop.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the read.
        """
        async with self.database.reading() as session:
            return await _holder(session, self.table_uuid, ref)

    async def _wait_out(self, ref: str, *, mine: str | None, doors_only: bool, until: float) -> None:
        """Return once no commit but the one holding ``mine`` holds ``ref``'s turn, as the ref's watch reads it, or at
        ``until`` (``monotonic``)."""
        watch = self._watch(ref)
        read = watch.join()
        try:
            while True:
                try:
                    holder, answered = await watch.answer(read, until)
                except _WaitOutlastedError:
                    log.warning("commit_turn_wait_outlasted", extra={"table_uuid": str(self.table_uuid), "ref": ref or None})
                    return
                except _WatchEndedError:
                    watch.leave()
                    watch = self._watch(ref)
                    read = watch.join()
                    continue
                if not _holds(holder, mine, doors_only=doors_only):
                    return
                # The next answer is a later read.
                read = answered + 1
        finally:
            watch.leave()

    def wait(self, ref: str | None, *, mine: str | None = None, until: float | None = None) -> None:
        """Return once no commit but the one holding ``mine`` holds ``ref``'s turn, or at ``until`` (a ``monotonic``
        deadline, :data:`HOLD` from now when ``None``), whichever comes first: a waiter outlasts no single hold, however
        many commits take the turn one after another. The calling thread parks on the pool's loop in one of
        :data:`catalog.core.config.COMMIT_TURN_THREAD_WAITERS` seats; with none free, the row is read once.

        Raises:
            CommitTurnBusyError: Every seat was taken and another commit holds the turn.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        deadline = monotonic() + HOLD.total_seconds() if until is None else until
        seats = _seats(self.database)
        if not seats.acquire(blocking=False):
            holder = self.database.read_blocking(partial(_holder, table_uuid=self.table_uuid, ref=_ref_key(ref)))
            if _holds(holder, mine, doors_only=False):
                raise CommitTurnBusyError(f"{COMMIT_TURN_THREAD_WAITERS} threads of this process already wait for a commit turn")
            return
        try:
            self.database.run_blocking(partial(self._wait_out, _ref_key(ref), mine=mine, doors_only=False, until=deadline))
        finally:
            seats.release()

    async def wait_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """:meth:`wait` from the event loop the pool runs on, holding no request thread and no seat, and stopping when the
        request is cancelled; then whether the row keeps a turn under ``mine``, read from the database, which the commit releases
        once it lands.

        Measured 2026-11-01 with the turn kept as a record on a local control root: 53 waiters on one held turn cost the
        process 32-35 millicores of CPU waiting in the loop, against 60-62 with each wait in a thread.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        return await self._waited(ref, mine=mine, doors_only=False)

    async def wait_doors_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """:meth:`wait_in_loop`, waiting out only a catalog door's turn, never one handed to a stock writer, which a stock
        writer's peers race.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        return await self._waited(ref, mine=mine, doors_only=True)

    async def _waited(self, ref: str | None, *, mine: str | None, doors_only: bool) -> bool:
        await self._wait_out(_ref_key(ref), mine=mine, doors_only=doors_only, until=monotonic() + HOLD.total_seconds())
        if mine is None:
            return False
        async with self.database.reading() as session:
            return await _keeps(session, self.table_uuid, _ref_key(ref), token=mine)

    async def _taking(self, ref: str, *, token: str, handed_to: str | None) -> str | None:
        try:
            async with self.database.filing() as session:
                return await _take(session, self.table_uuid, ref, token=token, handed_to=handed_to, hold=HOLD)
        finally:
            # Taken or found held, the row is not what the watch last read.
            self._wrote(ref)

    def take(self, ref: str | None) -> str:
        """Hold ``ref``'s turn for :data:`HOLD` for a catalog door's commit, once no other commit holds it, waiting
        :data:`HOLD` at most; the token :meth:`release` ends it with.

        Raises:
            CommitTurnBusyError: Another commit still held the turn after the wait, the wait found every seat taken, or
                the table's row went.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the take.
        """
        token, deadline = uuids.uuid4().hex, monotonic() + HOLD.total_seconds()
        while self.database.run_blocking(partial(self._taking, _ref_key(ref), token=token, handed_to=None)) != token:
            if monotonic() >= deadline:
                raise CommitTurnBusyError(f"another commit holds the turn on table {self.table_uuid}")
            self.wait(ref, mine=token, until=deadline)
        return token

    def hand(self, ref: str | None, writer: Writer) -> None:
        """Hand ``ref``'s turn to ``writer`` for :data:`HOLD`, unless another commit holds it now; a turn ``writer`` holds
        already is kept as it is.

        Raises:
            CommitTurnBusyError: Another commit holds the turn, or the table's row went.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the take.
        """
        if self.database.run_blocking(partial(self._taking, _ref_key(ref), token=writer.token, handed_to=writer.caller)) != writer.token:
            raise CommitTurnBusyError(f"another commit holds the turn on table {self.table_uuid}")

    async def _releasing(self, ref: str, token: str) -> bool:
        async with self.database.filing() as session:
            released = await _release(session, self.table_uuid, ref, token=token)
        if released:
            self._wrote(ref)
        return released

    def release(self, ref: str | None, token: str) -> None:
        """End the turn ``token`` holds on ``ref``, held or handed. Never raises: a turn this cannot end lapses at the hold
        its take named."""
        try:
            released = self.database.run_blocking(partial(self._releasing, _ref_key(ref), token))
        except Exception as exc:  # noqa: BLE001 — a release runs in a `finally`, and must not replace the commit's own outcome
            log.warning("commit_turn_not_released", extra={"table_uuid": str(self.table_uuid), "reason": f"{type(exc).__name__}: {exc}"[:300]})
            return
        if not released:
            # Lapsed and taken by another commit since, or gone with the table's row.
            log.warning("commit_turn_gone", extra={"table_uuid": str(self.table_uuid)})

    @contextmanager
    def held(self, ref: str | None) -> Generator[str]:
        """``ref``'s turn held while the block runs, its token handed to the block.

        Raises:
            CommitTurnBusyError: Another commit still held the turn after the wait, or the table's row went; the block did
                not run.
            ServiceUnavailableError: The catalog's database did not answer the take; the block did not run.
        """
        token = self.take(ref)
        try:
            yield token
        finally:
            self.release(ref, token)
