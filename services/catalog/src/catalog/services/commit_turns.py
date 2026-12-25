"""The turn that lets a commit which lost its race to other writers land next (ADR 0186).

Each commit must follow the version it was planned on, so a slow writer can lose to faster ones until its attempts run out.
A commit that loses takes the turn of its ref, or is handed it, and the other writers wait. A writer that waits
`HOLD` in all goes on without a turn, and a turn lapses after `HOLD`, so a holder that died stalls the ref no longer.

A turn is a row of `rask.commit_turns`, judged on the database's clock. All waiters of a ref in one process share one
reader of its row, because a reader each took the whole CPU limit at some fifty waiters.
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
from enum import StrEnum
from functools import partial
from time import monotonic
from typing import Final

import psycopg
from opentelemetry import metrics, trace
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
from lakehouse.process.spans import mark_failed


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

#: How long a turn is held. A client's Lance retries its commit for 30 s (`DEFAULT_COMMIT_RETRY_TIMEOUT`, Lance 13.0.0), and
#: its retries can come more than ten seconds after the 409, so a shorter turn would lapse before them.
HOLD: Final = timedelta(seconds=30)

#: For each pool, the seats that bound how many threads wait for a turn at once.
_THREAD_WAITER_SEATS: Final[weakref.WeakKeyDictionary[Database, threading.BoundedSemaphore]] = weakref.WeakKeyDictionary()
_SEATS_MADE: Final = threading.Lock()


def _seats(database: Database) -> threading.BoundedSemaphore:
    """The seats of `database`, made on first use."""
    with _SEATS_MADE:
        if (seats := _THREAD_WAITER_SEATS.get(database)) is None:
            seats = _THREAD_WAITER_SEATS[database] = threading.BoundedSemaphore(COMMIT_TURN_THREAD_WAITERS)
        return seats


#: How long a watch sleeps between two reads: the first sleep, and the longest that doubling reaches.
_POLL_SECONDS: Final = 0.02
_POLL_CAP_SECONDS: Final = 0.25

#: The oldest read a joining waiter may share.
_SHARED_READ_SECONDS: Final = 0.1

#: Bounds the exponent in `backoff`, since a float overflows at 2**1024.
_MAX_DOUBLINGS: Final = 64

#: The key of main, which Lance names by no branch.
_MAIN: Final = ""


tracer = trace.get_tracer(__name__)

#: Boundaries up to `HOLD`: under the SDK's defaults every wait below 5 s would land in one bucket.
_wait_duration = metrics.get_meter("lance.catalog").create_histogram(
    "catalog.commit_turn.wait.duration",
    unit="s",
    description="How long a commit waited while another held the turn of its ref, or until it had the turn itself, by how the wait ended.",
    explicit_bucket_boundaries_advisory=[0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0],
)


class _WaitEnd(StrEnum):
    """How a commit's wait for a turn ended. A wait that the database failed is not recorded."""

    #: No other commit held the turn at the first look.
    FREE = "free"
    #: Another commit held it first, and then it was free.
    WAITED = "waited"
    #: Another commit still held it at the deadline.
    OUTLASTED = "outlasted"
    #: The commit was refused the wait or the turn: too many threads were waiting, or the table ended.
    BUSY = "busy"


def _record_wait(began: float, end: _WaitEnd) -> None:
    _wait_duration.record(monotonic() - began, {"lance.catalog.outcome": end.value})


def _ref_key(ref: str | None) -> str:
    return _MAIN if ref is None else ref


#: The foreign key violation of a take whose table's row is gone.
_NO_TABLE_ROW: Final = "23503"
#: A deadlock, between a take and the ending of its table.
_DEADLOCK: Final = "40P01"


def backoff(attempt: int, *, first: float, cap: float) -> float:
    """The seconds to wait after attempt number `attempt`, counted from 0.

    It is `first` doubled for each attempt, at most `cap`, plus up to half as much again at random, so that writers waiting
    on one row do not all come back at once.
    """
    wait = min(first * 2.0 ** min(attempt, _MAX_DOUBLINGS), cap)
    return wait + random.uniform(0, wait / 2)  # noqa: S311 — spreads racing writers, guards nothing


class Writer(BaseModel):
    """A client's own Lance writer, which commits through `version/create`."""

    model_config = ConfigDict(frozen=True)

    #: The verified caller. Empty when authentication is off.
    caller: str
    #: The uuid of the transaction it staged. pylance keeps it when it stages the commit again (13.0.0).
    transaction: str = Validated(min_length=1)

    @property
    def token(self) -> str:
        """The token its turn is held under. It includes the caller, so nobody else can use the turn."""
        return f"{self.caller}#{self.transaction}"


class CommitTurnBusyError(Exception):
    """The turn could not be had: another commit still held it, too many threads were waiting, or the table ended."""


class CommitTurnRow(SQLModel, table=True):
    """One ref's turn. It is deleted with its table's row."""

    __tablename__ = "commit_turns"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    token: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    handed_to: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    taken_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class Holder(BaseModel):
    """The commit holding a ref's turn, as one read found it."""

    model_config = ConfigDict(frozen=True)

    token: str
    #: The caller of the `Writer` the turn was handed to. `None` when a commit of the catalog took it.
    handed_to: str | None
    #: The seconds the turn had left when it was read.
    left: float


def _holds(holder: Holder | None, mine: str | None, *, doors_only: bool) -> bool:
    """Whether a commit other than `mine` holds the turn. With `doors_only`, a turn handed to a `Writer` does not count."""
    return holder is not None and holder.token != mine and not (doors_only and holder.handed_to is not None)


def _sqlstate(exc: sa_exc.DBAPIError) -> str | None:
    return exc.orig.sqlstate if isinstance(exc.orig, psycopg.Error) else None


def _live(table_uuid: uuids.UUID, ref: str) -> tuple[ColumnElement[bool], ...]:
    """Selects the turn of `ref` unless it has lapsed."""
    return (col(CommitTurnRow.table_uuid) == table_uuid, col(CommitTurnRow.ref) == ref, col(CommitTurnRow.expires_at) > func.clock_timestamp())


async def _take(session: AsyncSession, table_uuid: uuids.UUID, ref: str, *, token: str, handed_to: str | None, hold: timedelta) -> str | None:
    """Take the turn for `token` unless another commit holds it, and answer the token that holds it now.

    `None` when the other commit's turn lapsed between the two statements. Taking is one statement, so that of two takers
    at once only one succeeds.
    """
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
            return str(taken[0])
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
    return (await session.exec(select(literal(value=True)).where(*_live(table_uuid, ref), col(CommitTurnRow.token) == token))).first() is not None


async def _release(session: AsyncSession, table_uuid: uuids.UUID, ref: str, *, token: str) -> bool:
    released = await session.exec(
        delete(CommitTurnRow)
        .where(col(CommitTurnRow.table_uuid) == table_uuid, col(CommitTurnRow.ref) == ref, col(CommitTurnRow.token) == token)
        .returning(col(CommitTurnRow.token))
    )
    return released.first() is not None


class _WaitOutlastedError(Exception):
    """A waiter's deadline came first."""


class _WatchEndedError(Exception):
    """A watch failed by itself while it had waiters. Each of them must join a new one."""


class _Watch:
    """Reads one ref's turn for all its waiters in this process, in one task that runs while there are any.

    Everything here runs on the loop of the database pool, so there is no lock. Reads are numbered, and a waiter names the
    first read it may use by its number: two times from `monotonic` can be equal, two numbers cannot.
    """

    def __init__(self, turns: TableTurns, ref: str, watches: dict[tuple[uuids.UUID, str], _Watch]) -> None:
        self._turns, self._ref, self._watches = turns, ref, watches
        #: The last answer, the number of its read, and when that read began.
        self._answer: Holder | Exception | None = None
        self._answered_read = 0
        self._answered_at = float("-inf")
        #: How many reads have begun, and when the one now running began.
        self._begun = 0
        self._reading_since: float | None = None
        #: The first read begun after this process last wrote the turn. New waiters may use none before it.
        self._fresh_read = 1
        #: What the remaining waiters raise once the reads have ended.
        self._ended: Exception | None = None
        self._answered = asyncio.Event()
        self._poked = asyncio.Event()
        self._waiters = 0
        self._task: asyncio.Task[None] | None = None

    @property
    def _key(self) -> tuple[uuids.UUID, str]:
        return self._turns.table_uuid, self._ref

    def join(self) -> int:
        """Add a waiter, and answer the number of the first read it may use."""
        self._waiters += 1
        if self._task is None:
            # An empty context, so that the reads do not run inside the trace or transaction of the first waiter.
            self._task = asyncio.get_running_loop().create_task(self._run(), context=contextvars.Context())
        shared_from = monotonic() - _SHARED_READ_SECONDS
        if self._answered_read >= self._fresh_read and self._answered_at >= shared_from:
            return self._answered_read
        if self._reading_since is not None and self._begun >= self._fresh_read and self._reading_since >= shared_from:
            return self._begun
        self._poked.set()
        return self._begun + 1

    def leave(self) -> None:
        """Remove a waiter. The reads end when none is left."""
        self._waiters -= 1
        if not self._waiters:
            self._poked.set()

    def wrote(self) -> None:
        """Read the row again at once, because this process changed the turn. New waiters use no read begun before now."""
        self._fresh_read = self._begun + 1
        self._poked.set()

    async def answer(self, read: int, until: float) -> tuple[Holder | None, int]:
        """The answer of read number `read` or a later one, and that read's number.

        Raises:
            _WaitOutlastedError: None came by `until`, a time of `monotonic`.
            _WatchEndedError: The watch failed before that read.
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
                # A type of its own, because a read can raise `TimeoutError` too, when it opens a connection.
                raise _WaitOutlastedError from outlasted
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer, self._answered_read

    def _publish(self, answer: Holder | Exception | None, read: int, began: float) -> None:
        self._answer, self._answered_read, self._answered_at = answer, read, began
        answered, self._answered = self._answered, asyncio.Event()
        answered.set()

    async def _run(self) -> None:
        """Read in a trace of the watch's own. Without this span each read would be a trace by itself."""
        attributes = {"lance.catalog.table_uuid": str(self._turns.table_uuid)}
        with tracer.start_as_current_span("catalog.commit_turn.watch", attributes=attributes, record_exception=False, set_status_on_exception=False) as span:
            if (failure := await self._read_for_the_waiters()) is not None:
                mark_failed(span, type(failure))

    async def _read_for_the_waiters(self) -> Exception | None:
        """Read until no waiter is left, and return what ended the reads before that."""
        # Whatever ends the reads, the waiters must be answered, or each would wait out its whole deadline.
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
                    return exc
                finally:
                    self._reading_since = None
                self._publish(holder, read, began)
                if not self._poked.is_set():
                    attempt = await self._pause(holder, attempt)
        except Exception as exc:  # noqa: BLE001 — its waiters read again on a watch started anew, so none waits out its hold
            log.warning("commit_turn_watch_failed", extra={"table_uuid": str(self._turns.table_uuid), "reason": f"{type(exc).__name__}: {exc}"[:300]})
            ended.__cause__ = exc
            return exc
        finally:
            if self._watches.get(self._key) is self:
                del self._watches[self._key]
            self._ended = ended
            self._answered.set()
        return None

    async def _pause(self, holder: Holder | None, attempt: int) -> int:
        """Sleep until the next read is due, the turn lapses or the watch is poked, and answer the next attempt's number."""
        pause = backoff(attempt, first=_POLL_SECONDS, cap=_POLL_CAP_SECONDS)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(pause if holder is None else min(pause, max(holder.left, 0.0))):
                await self._poked.wait()
        return attempt + 1 if _POLL_SECONDS * 2**attempt < _POLL_CAP_SECONDS else attempt


#: Each pool's watches, by table and ref. Touch them only on that pool's loop.
_WATCHES: Final[weakref.WeakKeyDictionary[Database, dict[tuple[uuids.UUID, str], _Watch]]] = weakref.WeakKeyDictionary()


class TableTurns(BaseModel):
    """One table's commit turns. The methods that are not `async` block, and must not run on the event loop."""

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
        """The commit that holds the turn of `ref` now. Await it on the loop of the database pool.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the read.
        """
        async with self.database.reading() as session:
            return await _holder(session, self.table_uuid, ref)

    async def _wait_out(self, ref: str, *, mine: str | None, doors_only: bool, until: float) -> _WaitEnd:
        """Return once no commit but `mine` holds the turn, or at `until`, a time of `monotonic`."""
        end = _WaitEnd.FREE
        watch = self._watch(ref)
        read = watch.join()
        try:
            while True:
                try:
                    holder, answered = await watch.answer(read, until)
                except _WaitOutlastedError:
                    log.warning("commit_turn_wait_outlasted", extra={"table_uuid": str(self.table_uuid), "ref": ref or None})
                    return _WaitEnd.OUTLASTED
                except _WatchEndedError:
                    watch.leave()
                    watch = self._watch(ref)
                    read = watch.join()
                    continue
                if not _holds(holder, mine, doors_only=doors_only):
                    return end
                end = _WaitEnd.WAITED
                read = answered + 1
        finally:
            watch.leave()

    def wait(self, ref: str | None, *, mine: str | None = None, until: float | None = None) -> None:
        """Block until no other commit holds the turn of `ref`, or until the deadline.

        At most `COMMIT_TURN_THREAD_WAITERS` threads wait at once. One more does not wait: it looks once.

        Args:
            ref: The branch, or `None` for main.
            mine: The token of the caller's own turn, which it does not wait for.
            until: The deadline, a time of `monotonic`. `HOLD` from now when `None`.

        Raises:
            CommitTurnBusyError: Too many threads were waiting, and another commit holds the turn.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        began = monotonic()
        try:
            end = self._wait_in_thread(ref, mine=mine, until=began + HOLD.total_seconds() if until is None else until)
        except CommitTurnBusyError:
            _record_wait(began, _WaitEnd.BUSY)
            raise
        _record_wait(began, end)

    def _wait_in_thread(self, ref: str | None, *, mine: str | None, until: float) -> _WaitEnd:
        """Do what `wait` does until `until`, a time of `monotonic`, without recording the wait."""
        seats = _seats(self.database)
        if not seats.acquire(blocking=False):
            holder = self.database.read_blocking(partial(_holder, table_uuid=self.table_uuid, ref=_ref_key(ref)))
            if _holds(holder, mine, doors_only=False):
                raise CommitTurnBusyError(f"{COMMIT_TURN_THREAD_WAITERS} threads of this process already wait for a commit turn")
            return _WaitEnd.FREE
        try:
            return self.database.run_blocking(partial(self._wait_out, _ref_key(ref), mine=mine, doors_only=False, until=until))
        finally:
            seats.release()

    async def wait_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """Wait as `wait` does, for `HOLD` at most, without holding a thread. Await it on the loop of the database pool.

        Returns:
            Whether `mine` still holds the turn. If so, the caller releases it once its commit has landed.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        return await self._waited(ref, mine=mine, doors_only=False)

    async def wait_doors_in_loop(self, ref: str | None, *, mine: str | None = None) -> bool:
        """Wait as `wait_in_loop` does, but only for a turn that a commit of the catalog took.

        For one `Writer` against another. They race a turn handed to one of them, because more of their commits land that
        way than when they wait for each other. The catalog's own commits are faster and must wait for a handed turn.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused a read.
        """
        return await self._waited(ref, mine=mine, doors_only=True)

    async def _waited(self, ref: str | None, *, mine: str | None, doors_only: bool) -> bool:
        began = monotonic()
        _record_wait(began, await self._wait_out(_ref_key(ref), mine=mine, doors_only=doors_only, until=began + HOLD.total_seconds()))
        if mine is None:
            return False
        async with self.database.reading() as session:
            return await _keeps(session, self.table_uuid, _ref_key(ref), token=mine)

    async def _taking(self, ref: str, *, token: str, handed_to: str | None) -> str | None:
        try:
            async with self.database.filing() as session:
                return await _take(session, self.table_uuid, ref, token=token, handed_to=handed_to, hold=HOLD)
        finally:
            self._wrote(ref)

    def take(self, ref: str | None) -> str:
        """Take the turn of `ref` for a commit of the catalog, waiting `HOLD` at most, and answer the token to release it by.

        Raises:
            CommitTurnBusyError: Another commit still held the turn, too many threads were waiting, or the table ended.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the take.
        """
        token, began = uuids.uuid4().hex, monotonic()
        deadline = began + HOLD.total_seconds()
        end = _WaitEnd.FREE
        try:
            while self.database.run_blocking(partial(self._taking, _ref_key(ref), token=token, handed_to=None)) != token:
                if monotonic() >= deadline:
                    end = _WaitEnd.OUTLASTED
                    raise CommitTurnBusyError(f"another commit holds the turn on table {self.table_uuid}")
                end = _WaitEnd.WAITED
                self._wait_in_thread(ref, mine=token, until=deadline)
        except CommitTurnBusyError:
            _record_wait(began, end if end is _WaitEnd.OUTLASTED else _WaitEnd.BUSY)
            raise
        _record_wait(began, end)
        return token

    def hand(self, ref: str | None, writer: Writer) -> None:
        """Give the turn of `ref` to `writer` for `HOLD`. A turn it already holds is not made longer.

        Raises:
            CommitTurnBusyError: Another commit holds the turn, or the table ended.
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
        """End the turn that `token` holds on `ref`. Never raises: a turn it cannot end lapses by itself."""
        try:
            released = self.database.run_blocking(partial(self._releasing, _ref_key(ref), token))
        except Exception as exc:  # noqa: BLE001 — a release runs in a `finally`, and must not replace the commit's own outcome
            log.warning("commit_turn_not_released", extra={"table_uuid": str(self.table_uuid), "reason": f"{type(exc).__name__}: {exc}"[:300]})
            return
        if not released:
            # The turn lapsed and another commit took it, or the table ended.
            log.warning("commit_turn_gone", extra={"table_uuid": str(self.table_uuid)})

    @contextmanager
    def held(self, ref: str | None) -> Generator[str]:
        """Hold the turn of `ref` while the block runs, and give the block its token.

        Raises:
            CommitTurnBusyError: The turn could not be taken; the block did not run.
            ServiceUnavailableError: The catalog's database did not answer the take; the block did not run.
        """
        token = self.take(ref)
        try:
            yield token
        finally:
            self.release(ref, token)
