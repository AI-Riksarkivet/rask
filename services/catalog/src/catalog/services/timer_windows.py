"""A fixed timer of the catalog: a loop in its own process that runs its work once a window, on one replica at a time.

A tick's work (a relay, a reconcile, an expiry) depends on nothing that work does not need, so its timer is neither a bus
schedule nor a call from outside the process: it is a loop the process supervises (`lakehouse.process.supervision`),
which wakes once a window. Every replica runs every loop, and the work must run once a window however many there are,
and never on two replicas at once, so two things of the catalog's database decide who runs it (ADR 0230):

* **the timer's lock**, a session lock of the database (:meth:`lakehouse.database.Database.holding`) taken at once or not
  at all, which a replica holds while its work runs and which ends with the login holding it, so a replica that dies
  leaves nothing held; and
* **the window's row** (``rask.timer_windows``), which the lock's holder claims with one conditional upsert before it
  runs, so a window another replica ran is not run again.

A window is named by when it began on the DATABASE's clock, which every replica reads, so no two pods' clocks are
compared, and a period changed in git is due at its own next boundary whatever length the claimed window had. A row
dated more than a period after the database's own time was claimed by a clock that ran away: honoured, it would hold
every replica off until the time passed it, so it is claimed over like an old one.

A replica that finds the lock held leaves the window to the holder, whose work runs now; so a tick that outlasts its
window holds the next ones off, and the first turn after it ends runs the window it is in. Those turns report the window
the row last recorded, so a tick that hangs past three periods pages as a stopped timer. The holder asks its lock's
session every period, at most every five seconds, and cancels its work once the session ended, so a lock the server
ended (an operator's terminate, a failover, a client lost for about a minute) does not leave two replicas working.

Work that raises is logged and counted, and runs again at the next window: every tick's work is level-triggered, so a
window lost is time lost and nothing else. A native panic is no Exception, so it ends the loop, and the supervisor ends
the process.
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


log = logging.getLogger(__name__)

#: How soon a timer whose window could not be read or claimed reads it again, where its period is longer.
_RETRY_SECONDS: Final = 15.0
#: The longest a running tick goes without learning whether its lock still stands.
_WATCH_SECONDS: Final = 5.0
#: The shortest a timer waits between two turns, so a boundary met exactly is never a spin.
_SHORTEST_WAIT: Final = 0.05
#: What a timer's lock key starts with, apart from every other lock the catalog's database is asked for.
_LOCK_PREFIX: Final = "rask.timer:"

_meter = metrics.get_meter("lance.timers")
_turns = _meter.create_counter(
    "timer.turns",
    unit="{turn}",
    description="Turns each fixed timer's loop took in this process, by timer and by how the turn ended.",
)
#: Second-scale boundaries up to an hour: a tick that reads every table grows with the estate, and the SDK's default
#: boundaries are spaced for milliseconds, so every tick above 10 s would land in one bucket.
_work_duration = _meter.create_histogram(
    "timer.work.duration",
    unit="s",
    description="Seconds one run of a fixed timer's work took in the replica that claimed its window, by timer and by how the run ended.",
    explicit_bucket_boundaries_advisory=[0.05, 0.25, 1.0, 5.0, 15.0, 60.0, 150.0, 300.0, 600.0, 1800.0, 3600.0],
)
_last_claimed = _meter.create_gauge(
    "timer.last_claimed",
    unit="s",
    description="When the window this process last saw served began, as Unix seconds on the database's clock, by timer:"
    " a timer whose value stops moving has stopped running on every replica.",
)
_period = _meter.create_gauge(
    "timer.period",
    unit="s",
    description="The period git declares for each fixed timer this process runs, which a stopped timer's age is judged by.",
)

type _Work = Callable[[], Awaitable[object]]


class Outcome(StrEnum):
    """How one turn of a timer ended."""

    #: This replica claimed the window and its work returned.
    RAN = "ran"
    #: This replica claimed the window and its work raised.
    FAILED = "failed"
    #: The window is another replica's, was claimed before this turn, or another replica's work runs now.
    ELSEWHERE = "elsewhere"
    #: The service holds its timers, as through a read-only window: nothing was claimed.
    HELD = "held"
    #: The window could not be read or claimed, so nothing ran.
    UNREAD = "unread"


class Turn(BaseModel):
    """One turn of a timer: how it ended, the window it was about, and how long until the timer looks again."""

    model_config = ConfigDict(frozen=True)

    outcome: Outcome
    #: When the window began on the database's clock; none where the database was never asked or did not answer.
    window: datetime | None = None
    wait: float


class _Window(BaseModel):
    """The window the database's clock is in for one timer, and the window its row last recorded claimed."""

    model_config = ConfigDict(frozen=True)

    began: datetime
    until_next: float
    #: When the database's clock was read, on this process's monotonic clock, which every wait is measured from.
    read_at: float
    #: The window the timer's row last recorded claimed; none before its first claim.
    last: datetime | None
    #: Whether another turn already claimed this window: a row at or after it, and no more than a period past the clock.
    claimed: bool
    #: Whether the replica that claimed it is this one.
    claimed_here: bool


def _never() -> bool:
    return False


def _nothing() -> None:
    return None


class Timer:
    """One fixed timer of one replica: :meth:`run` is the loop a service keeps, :meth:`turn` one pass of it.

    Args:
        name: The timer's name, which its row, its lock and its metrics carry; one per kind of work.
        period: Seconds between two windows.
        work: What a claimed window runs.
        database: The catalog's database, whose clock names each window and whose lock and row decide who runs it.
        held: Whether the service holds its timers now; a held turn claims nothing and runs nothing.
        elsewhere: Run on a turn that finds the window another replica's: where a replica drops what only the replica
            that ran the tick knows, as a gauge the tick measured. Not run for the replica that claimed the window.
        holder: Who claims, as the row names it: the pod's host name unless given.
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
        # Every outcome's series at 0 from the loop's start: one born at its first turn has no 0 before it, so an alert
        # reading the counter's increase would miss a timer's first failed turn.
        for outcome in Outcome:
            _turns.add(0, {"timer": self.name, "outcome": outcome.value})
        while True:
            turn = await self.turn()
            await asyncio.sleep(turn.wait)

    async def turn(self) -> Turn:
        """Run the work if this replica takes the timer's lock and claims the window the database's clock is in; how long
        until the next turn."""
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
                    # Another replica's work runs now. The window served is the one the row last recorded, so a tick
                    # that hangs holds its timer's age still and pages, rather than reading as served every window.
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
            # The work ran and the lock's login did not close cleanly: the lock ended with it either way.
            log.warning("timer_lock_release_failed", extra={"timer": self.name, "error": str(exc)[:300]})
        return self._ended(outcome, window.began, window.until_next - (monotonic() - window.read_at))

    async def _run_work(self, lock: SessionLock) -> Outcome:
        """Run the work while ``lock`` stands, and cancel it once the lock's session ends.

        A lock the server ended lets another replica take it, so the work stops rather than run beside that replica's. A
        call the work handed to a thread finishes on its thread; every tick is level-triggered, so the next window
        repairs what one cut short.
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
            return Outcome.FAILED
        error = work.exception()
        if error is None:
            return Outcome.RAN
        if not isinstance(error, Exception):
            # A native panic is no Exception: it ends the loop, and the supervisor ends the process.
            raise error
        log.error("timer_work_failed", extra={"timer": self.name}, exc_info=error)
        return Outcome.FAILED

    def _served_elsewhere(self, window: _Window, *, served: datetime | None, ran_here: bool) -> Turn:
        """A turn that leaves ``window`` to the replica that claimed it or whose work runs now; ``served`` is the newest
        window this turn saw claimed.

        A wait is measured on the monotonic clock and a window on the database's, so the replica that ran a window can
        turn again inside it. What its tick measured is still the only reading of that window, so only a replica that did
        not run it drops what it holds.
        """
        if served is not None:
            _last_claimed.set(served.timestamp(), {"timer": self.name})
        if not ran_here:
            self._elsewhere()
        return self._ended(Outcome.ELSEWHERE, window.began, window.until_next - (monotonic() - window.read_at))

    def _unread(self, exc: LanceNamespaceError | psycopg.Error) -> Turn:
        log.warning("timer_claim_unread", extra={"timer": self.name, "error": str(exc)[:300]}, exc_info=exc)
        return self._ended(Outcome.UNREAD, None, min(self._period, _RETRY_SECONDS))

    def _ended(self, outcome: Outcome, window: datetime | None, wait: float) -> Turn:
        _turns.add(1, {"timer": self.name, "outcome": outcome.value})
        return Turn(outcome=outcome, window=window, wait=max(wait, _SHORTEST_WAIT))

    async def _window(self, session: AsyncSession) -> _Window:
        """The window the database's clock is in, and whether a turn already claimed it."""
        now = (await session.exec(select(func.clock_timestamp()))).one()
        read_at = monotonic()
        began = datetime.fromtimestamp((now.timestamp() // self._period) * self._period, UTC)
        until_next = (began + timedelta(seconds=self._period) - now).total_seconds()
        row = await session.get(Row, self.name)
        # A row a little ahead of this read's time is still another replica's window: a later read on another connection
        # may stamp a later instant. Only one more than a period ahead was claimed by a clock that ran away.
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
        """Record ``window`` claimed by this replica, unless the row already holds it or a later window not ahead of the
        database's clock by more than a period; whether it landed."""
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
