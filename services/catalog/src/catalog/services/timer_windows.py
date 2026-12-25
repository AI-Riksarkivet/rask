"""A timer that every replica runs as a loop, and whose work runs once a window, on one replica at a time.

A replica runs a window's work while it holds the timer's session lock, and only after it has claimed the window in
`rask.timer_windows`. The lock ends with the login that holds it, so a replica that dies holds nothing. Windows are named by
the database's clock, so the pods' clocks are never compared.

Work that raises is logged and counted, and runs again at the next window, so it must be safe to repeat and to cut short.
"""

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from time import monotonic
from typing import Final

import psycopg
from lance_namespace import LanceNamespaceError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import TimerWindowRow as Row
from lakehouse.database import Database, SessionLock
from lakehouse.process.turns import turn_failed, turn_trace


log = logging.getLogger(__name__)

#: The longest a timer waits after a turn that could not read or claim its window.
_RETRY_SECONDS: Final = 15.0
#: The longest between two checks that a running tick still holds its lock.
_WATCH_SECONDS: Final = 5.0
#: The shortest wait between two turns, so a turn that ends on a boundary does not spin.
_SHORTEST_WAIT: Final = 0.05
#: Keeps the timers' lock keys apart from the database's other lock keys.
_LOCK_PREFIX: Final = "rask.timer:"

_meter = metrics.get_meter("lance.timers")
_turns = _meter.create_counter(
    "timer.turns",
    unit="{turn}",
    description="Turns each timer took in this process, by timer and by how the turn ended.",
)
#: Boundaries up to an hour: under the SDK's defaults every tick above 10 s would land in one bucket.
_work_duration = _meter.create_histogram(
    "timer.work.duration",
    unit="s",
    description="Seconds one run of a timer's work took, by timer and by how the run ended.",
    explicit_bucket_boundaries_advisory=[0.05, 0.25, 1.0, 5.0, 15.0, 60.0, 150.0, 300.0, 600.0, 1800.0, 3600.0],
)
_last_claimed = _meter.create_gauge(
    "timer.last_claimed",
    unit="s",
    description="When the newest window this process saw claimed began, as Unix seconds on the database's clock, by timer."
    " A value that stops moving means the timer runs on no replica.",
)
_period = _meter.create_gauge(
    "timer.period",
    unit="s",
    description="Seconds between two windows of each timer this process runs.",
)

type _Work = Callable[[], Awaitable[object]]


class Outcome(StrEnum):
    """How one turn of a timer ended."""

    #: This replica claimed the window and its work returned.
    RAN = "ran"
    #: This replica claimed the window and its work raised.
    FAILED = "failed"
    #: The window was already claimed, or another replica's work runs now.
    ELSEWHERE = "elsewhere"
    #: The service holds its timers, for example while it is read-only. Nothing was claimed.
    HELD = "held"
    #: The window could not be read or claimed, so nothing ran.
    UNREAD = "unread"


class Turn(BaseModel):
    """How one turn of a timer ended, and the seconds to wait before the next."""

    model_config = ConfigDict(frozen=True)

    outcome: Outcome
    #: When the window began on the database's clock; `None` where the database was not asked or did not answer.
    window: datetime | None = None
    wait: float


class _Window(BaseModel):
    """The window the database's clock is in for one timer."""

    model_config = ConfigDict(frozen=True)

    began: datetime
    until_next: float
    #: When the database's clock was read, on this process's monotonic clock.
    read_at: float
    #: The window the timer's row holds; `None` before the first claim.
    last: datetime | None
    #: Whether some turn has claimed this window.
    claimed: bool
    #: Whether this replica claimed it.
    claimed_here: bool


def _never() -> bool:
    return False


def _nothing() -> None:
    return None


class Timer:
    """One timer in one replica.

    Args:
        name: Names the timer's row, lock and metrics, so each kind of work needs its own.
        period: Seconds between two windows. Zero or less raises `ValueError`.
        work: What a claimed window runs.
        database: The catalog's database.
        held: Whether the service holds its timers now. A held turn claims and runs nothing.
        elsewhere: Runs on a turn that leaves the window to another replica, to drop what only the replica that ran the tick
            knows, such as a gauge the tick measured.
        holder: The name this replica claims under: the pod's host name unless given.
    """

    def __init__(
        self,
        name: str,
        *,
        period: float,
        work: _Work,
        database: Database,
        held: Callable[[], bool] = _never,
        elsewhere: Callable[[], None] = _nothing,
        holder: str | None = None,
    ) -> None:
        if period <= 0:
            raise ValueError(f"timer {name!r} needs a period above zero seconds, got {period}")
        self.name = name
        self._period = period
        self._work = work
        self._database = database
        self._held = held
        self._elsewhere = elsewhere
        self._holder = holder or socket.gethostname()

    async def run(self) -> None:
        """Take turn after turn for as long as the process runs."""
        _period.set(self._period, {"timer": self.name})
        # Without a 0 to rise from, an alert on the counter's increase would miss the first failed turn.
        for outcome in Outcome:
            _turns.add(0, {"timer": self.name, "outcome": outcome.value})
        while True:
            turn = await self.turn()
            await asyncio.sleep(turn.wait)

    async def turn(self) -> Turn:
        """Run the work if this replica takes the timer's lock and claims the current window, all in one trace."""
        with turn_trace(f"timer {self.name}", {"timer": self.name}) as span:
            turn = await self._taken()
            span.set_attribute("outcome", turn.outcome.value)
            return turn

    async def _taken(self) -> Turn:
        if self._held():
            log.info("timer_held", extra={"timer": self.name})
            return self._ended(Outcome.HELD, None, self._period)
        try:
            async with self._database.reading() as session:
                window = await self._window(session)
        except LanceNamespaceError as exc:
            return self._unread(exc)
        if window.claimed:
            return self._served_elsewhere(window, served=window.last, ran_here=window.claimed_here)
        outcome: Outcome | None = None
        try:
            async with self._database.holding(f"{_LOCK_PREFIX}{self.name}") as lock:
                if not lock.taken:
                    # Another replica's work runs now. Reporting the window the row holds lets a tick that hangs show as a
                    # stopped timer.
                    return self._served_elsewhere(window, served=window.last, ran_here=False)
                async with self._database.writing() as session:
                    claimed = await self._claim(session, window.began)
                if not claimed:
                    return self._served_elsewhere(window, served=window.began, ran_here=False)
                _last_claimed.set(window.began.timestamp(), {"timer": self.name})
                outcome = await self._run_work(lock)
        except (LanceNamespaceError, psycopg.Error) as exc:
            if outcome is None:
                return self._unread(exc)
            # The work ran; the lock ended with its login, even one that did not close cleanly.
            log.warning("timer_lock_release_failed", extra={"timer": self.name, "error": str(exc)[:300]})
        return self._ended(outcome, window.began, window.until_next - (monotonic() - window.read_at))

    async def _run_work(self, lock: SessionLock) -> Outcome:
        """Run the work, and cancel it if the lock's session ends, since another replica may then take the lock.

        A call the work handed to a thread still finishes on that thread.
        """
        started = monotonic()
        work = asyncio.ensure_future(self._work())
        watch = asyncio.ensure_future(lock.lost(every=min(self._period, _WATCH_SECONDS)))
        try:
            await asyncio.wait((work, watch), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (work, watch):
                task.cancel()
            await asyncio.gather(work, watch, return_exceptions=True)
        outcome = self._how_it_ended(work)
        _work_duration.record(monotonic() - started, {"timer": self.name, "outcome": outcome.value})
        return outcome

    def _how_it_ended(self, work: asyncio.Future[object]) -> Outcome:
        if work.cancelled():
            log.error("timer_lock_lost", extra={"timer": self.name})
            turn_failed(asyncio.CancelledError)
            return Outcome.FAILED
        error = work.exception()
        if error is None:
            return Outcome.RAN
        if not isinstance(error, Exception):
            # A native library's panic is no Exception: it ends the loop, and the supervisor ends the process.
            raise error
        log.error("timer_work_failed", extra={"timer": self.name}, exc_info=error)
        turn_failed(type(error))
        return Outcome.FAILED

    def _served_elsewhere(self, window: _Window, *, served: datetime | None, ran_here: bool) -> Turn:
        """End a turn that runs nothing. `served` is the newest window this turn saw claimed.

        The replica that ran a window can turn again inside it, since waits follow another clock than windows do. It keeps
        what its tick measured, so `elsewhere` runs only where `ran_here` is false.
        """
        if served is not None:
            _last_claimed.set(served.timestamp(), {"timer": self.name})
        if not ran_here:
            self._elsewhere()
        return self._ended(Outcome.ELSEWHERE, window.began, window.until_next - (monotonic() - window.read_at))

    def _unread(self, exc: LanceNamespaceError | psycopg.Error) -> Turn:
        log.warning("timer_claim_unread", extra={"timer": self.name, "error": str(exc)[:300]}, exc_info=exc)
        turn_failed(type(exc))
        return self._ended(Outcome.UNREAD, None, min(self._period, _RETRY_SECONDS))

    def _ended(self, outcome: Outcome, window: datetime | None, wait: float) -> Turn:
        _turns.add(1, {"timer": self.name, "outcome": outcome.value})
        return Turn(outcome=outcome, window=window, wait=max(wait, _SHORTEST_WAIT))

    async def _window(self, session: AsyncSession) -> _Window:
        """The window the database's clock is in, and whether some turn has claimed it."""
        now = (await session.exec(select(func.clock_timestamp()))).one()
        read_at = monotonic()
        began = datetime.fromtimestamp((now.timestamp() // self._period) * self._period, UTC)
        until_next = (began + timedelta(seconds=self._period) - now).total_seconds()
        row = await session.get(Row, self.name)
        # A row a little ahead of this read is another replica's claim, made a moment later. One more than a period ahead was
        # written while the clock was wrong; honouring it would stop the timer until that time came.
        claimed = row is not None and began <= row.window_start <= now + timedelta(seconds=self._period)
        return _Window(
            began=began,
            until_next=until_next,
            read_at=read_at,
            last=None if row is None else row.window_start,
            claimed=claimed,
            claimed_here=claimed and row is not None and row.claimed_by == self._holder,
        )

    async def _claim(self, session: AsyncSession, window: datetime) -> bool:
        """Claim `window` for this replica. `False` if the row holds it or a later one at most a period ahead of the clock."""
        statement = insert(Row).values(timer=self.name, window_start=window, claimed_by=self._holder, claimed_at=func.clock_timestamp())
        landed = await session.exec(
            statement.on_conflict_do_update(
                index_elements=[col(Row.timer)],
                set_={
                    "window_start": statement.excluded.window_start,
                    "claimed_by": statement.excluded.claimed_by,
                    "claimed_at": statement.excluded.claimed_at,
                },
                where=or_(
                    col(Row.window_start) < statement.excluded.window_start,
                    col(Row.window_start) > func.clock_timestamp() + timedelta(seconds=self._period),
                ),
            ).returning(col(Row.timer))
        )
        return landed.first() is not None


__all__ = ["Outcome", "Timer", "Turn"]
