"""Holds on a table's history, so that no tag or branch is written while old versions are deleted.

Lance's `cleanup_old_versions` reads the tags and branches once, at its start. A tag or branch written while it runs can
therefore point at a version that it then deletes. Whoever does either takes a hold first. A hold is a row in
`rask.history_holds`, and `_EXCLUSIVE` says which kinds of work cannot hold one table at the same time.

A hold lasts for `HOLD` and is renewed while its work runs, so a crashed holder blocks the table for `HOLD` at most. All
times are the database's, so that the clocks of two pods need not agree.

Everything here blocks: call it from a worker thread.
"""

import logging
import threading
import uuid as uuids
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from time import monotonic
from typing import Final, cast

import psycopg
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, PrivateAttr, SkipValidation
from sqlalchemy import Column, DateTime, ForeignKey, Index, Text, Uuid, func, literal, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field, SQLModel, col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA, Database
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = [
    "HOLD",
    "RENEWAL_RETRY",
    "HistoryEndedError",
    "HistoryFencedError",
    "HistoryHoldRow",
    "HistoryWork",
    "Hold",
    "TableHistory",
]


log = logging.getLogger(__name__)


#: How long a hold lasts after it was taken or last renewed. It is renewed at a third of this.
HOLD: Final = timedelta(minutes=15)

#: How long to wait before another attempt to renew when the database did not answer.
RENEWAL_RETRY: Final = timedelta(seconds=5)

_LOCK_WAIT: Final = text("SET LOCAL lock_timeout = '10s'")
#: The lock under which holds on one table are taken. It is released when the transaction ends.
_TABLE_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
#: Keeps this lock's keys apart from the other advisory locks in the database.
_LOCK_KEY: Final = "rask.history:"
#: Postgres's code for a lock timeout.
_LOCK_NOT_AVAILABLE: Final = "55P03"
#: Postgres's code for a foreign key violation: the table has no row.
_NO_TABLE_ROW: Final = "23503"
#: Postgres's code for a transaction that was ended to break a deadlock.
_DEADLOCK: Final = "40P01"


class HistoryWork(StrEnum):
    """What a holder does to the table's history."""

    #: Deletes old versions.
    RECLAIM = "reclaim"
    #: Writes a tag, or moves a branch.
    REFS = "refs"
    #: Creates a branch. Only one at a time, because each checks its name against the branches that exist, and nothing in
    #: the store would refuse both `a` and `a/b`, whose files would then mix.
    BRANCH = "branch"
    #: Restores a hidden branch or deletes it for good. It holds the history alone, because between its writes neither a
    #: branch nor a tag may keep the version that the branch starts from.
    HIDDEN = "hidden"


#: The kinds of work that cannot hold one table together. A set of one kind excludes another of the same kind.
_EXCLUSIVE: Final = frozenset(
    {
        frozenset({HistoryWork.RECLAIM, HistoryWork.REFS}),
        frozenset({HistoryWork.RECLAIM, HistoryWork.BRANCH}),
        frozenset({HistoryWork.BRANCH}),
        *(frozenset({HistoryWork.HIDDEN, work}) for work in HistoryWork),
    }
)


def _excludes(held: HistoryWork, work: HistoryWork) -> bool:
    """Whether work of these two kinds cannot go on at the same time."""
    return frozenset({held, work}) in _EXCLUSIVE


class HistoryFencedError(Exception):
    """Other work holds the table's history, or that could not be found out in time. Retrying later can succeed."""


class HistoryEndedError(HistoryFencedError):
    """The table has no row any more, so its history cannot be held."""


class HistoryHoldRow(SQLModel, table=True):
    """One hold. The rows of a table are deleted with it."""

    __tablename__ = "history_holds"
    __table_args__ = (Index("history_holds_of_table", "table_uuid"), {"schema": SCHEMA})

    token: uuids.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False))
    work: HistoryWork = Field(sa_column=Column(Text(collation="C"), nullable=False))
    held_by: str | None = Field(default=None, sa_column=Column(Text, nullable=False, server_default=func.current_setting("application_name")))
    taken_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


def _sqlstate(exc: sa_exc.DBAPIError) -> str | None:
    return exc.orig.sqlstate if isinstance(exc.orig, psycopg.Error) else None


async def _take(session: AsyncSession, table_uuid: uuids.UUID, work: HistoryWork, *, hold: timedelta) -> uuids.UUID:
    """Add a hold on the table, unless one that excludes it is there."""
    # Without the lock, two transactions could each insert a hold and not see the other's.
    connection = await session.connection()
    try:
        await connection.execute(_LOCK_WAIT)
        await connection.execute(_TABLE_LOCK, {"key": f"{_LOCK_KEY}{table_uuid}"})
        await session.exec(delete(HistoryHoldRow).where(col(HistoryHoldRow.table_uuid) == table_uuid, col(HistoryHoldRow.expires_at) <= func.clock_timestamp()))
        # One that expired since the delete still counts, which can only cause a refusal too many.
        held = (await session.exec(select(HistoryHoldRow).where(col(HistoryHoldRow.table_uuid) == table_uuid))).all()
        if other := next((row for row in held if _excludes(HistoryWork(row.work), work)), None):
            raise HistoryFencedError(
                f"a {other.work} holds this table's history until {other.expires_at.isoformat()}, so no {work} may start; retry once it ends"
            )
        token = uuids.uuid4()
        now = (await session.exec(select(func.clock_timestamp()))).one()
        await session.exec(
            insert(HistoryHoldRow).values(token=literal(token, Uuid), table_uuid=literal(table_uuid, Uuid), work=str(work), taken_at=now, expires_at=now + hold)
        )
    except sa_exc.DBAPIError as exc:
        if (state := _sqlstate(exc)) == _LOCK_NOT_AVAILABLE:
            raise HistoryFencedError(f"another take of this table's history held its lock past the wait, so no {work} may start; retry") from exc
        if state == _DEADLOCK:
            # The delete of the table's row, which deletes its holds, can deadlock with the delete of an expired hold here.
            raise HistoryFencedError(f"this table's history was being ended as the take judged it, so no {work} may start; retry") from exc
        if state == _NO_TABLE_ROW:
            raise HistoryEndedError("the table ended, so its history is held by nobody; describe it again") from exc
        raise
    return token


async def _renew(session: AsyncSession, token: uuids.UUID, *, hold: timedelta) -> bool:
    renewed = await session.exec(
        update(HistoryHoldRow)
        .where(col(HistoryHoldRow.token) == token, col(HistoryHoldRow.expires_at) > func.clock_timestamp())
        .values(expires_at=func.clock_timestamp() + hold)
        .returning(col(HistoryHoldRow.token))
    )
    return renewed.first() is not None


async def _release(session: AsyncSession, token: uuids.UUID) -> tuple[HistoryWork, datetime, bool] | None:
    released = await session.exec(
        delete(HistoryHoldRow)
        .where(col(HistoryHoldRow.token) == token)
        .returning(col(HistoryHoldRow.work), col(HistoryHoldRow.taken_at), col(HistoryHoldRow.expires_at) <= func.clock_timestamp())
    )
    row = released.first()
    if row is None:
        return None
    taken_at = cast("datetime", row[1])  # SQLAlchemy types a returned column as Any
    return HistoryWork(row[0]), taken_at, bool(row[2])


async def _table_stands(session: AsyncSession, table_uuid: uuids.UUID) -> bool:
    """Whether the table still has its row."""
    return (await session.exec(select(literal(value=True)).where(col(GovernedObjectRow.object_uuid) == table_uuid))).first() is not None


class Hold(BaseModel):
    """A hold that is being renewed. Check `lost` before each step that deletes something."""

    model_config = ConfigDict(frozen=True)

    token: str
    _lost: threading.Event = PrivateAttr(default_factory=threading.Event)

    @property
    def lost(self) -> bool:
        """Whether the hold has expired, so that other work may have started on the table."""
        return self._lost.is_set()

    def lose(self) -> None:
        """Mark the hold as lost."""
        self._lost.set()


class TableHistory(BaseModel):
    """The holds on one table's history."""

    # `arbitrary_types_allowed` is for `database`.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    table_uuid: str

    def take(self, work: HistoryWork) -> str:
        """Take a hold that nothing renews, and return its token. Prefer `held` for work that can last.

        Raises:
            HistoryFencedError: Other work holds the table, or its lock was not free within ten seconds.
            HistoryEndedError: The table has no row any more.
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the statement.
        """
        token = self.database.file_blocking(partial(_take, table_uuid=uuids.UUID(self.table_uuid), work=work, hold=HOLD))
        return token.hex

    def renew(self, token: str) -> bool:
        """Extend a hold to `HOLD` from now. False where it has expired, since other work may have started by then.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the statement.
        """
        return self.database.file_blocking(partial(_renew, token=uuids.UUID(token), hold=HOLD))

    def release(self, token: str) -> None:
        """End a hold. A failure is logged and not raised, because the hold expires on its own."""
        try:
            released = self.database.file_blocking(partial(_release, token=uuids.UUID(token)))
        except Exception as exc:  # noqa: BLE001 — a release runs in a `finally`, and must not replace the work's own outcome
            log.warning("history_hold_not_released", extra={"table_uuid": self.table_uuid, "reason": f"{type(exc).__name__}: {exc}"[:300]})
            return
        if released is None:
            # Expected where the holder deleted the table's row. Otherwise the hold expired and a later one replaced it.
            try:
                stands = self.database.read_blocking(partial(_table_stands, table_uuid=uuids.UUID(self.table_uuid)))
            except Exception:  # noqa: BLE001 — the warning is the safe answer when the read fails
                stands = True
            if stands:
                log.warning("history_hold_gone", extra={"table_uuid": self.table_uuid})
            return
        work, taken_at, outlived = released
        if outlived:
            log.error("history_hold_outlived", extra={"table_uuid": self.table_uuid, "work": work, "held_since": taken_at.isoformat()})

    def _keep(self, hold: Hold, stopped: threading.Event, *, asked: float) -> None:
        """Renew a hold until `stopped` is set, and mark it as lost once it has expired.

        The end of the hold is counted on this process's own clock from before the request (`asked`), so it is never
        later than the end that the database counts.
        """
        ends = asked + HOLD.total_seconds()
        wait = HOLD.total_seconds() / 3
        while not stopped.wait(wait):
            started = monotonic()
            try:
                held = self.renew(hold.token)
            except Exception as exc:  # noqa: BLE001 — tried again while the hold lasts
                log.warning("history_hold_not_renewed", extra={"table_uuid": self.table_uuid, "reason": f"{type(exc).__name__}: {exc}"[:300]})
                if monotonic() < ends:
                    wait = min(RENEWAL_RETRY.total_seconds(), max(ends - monotonic(), 0.0))
                    continue
                held = False
            if held:
                ends = started + HOLD.total_seconds()
                wait = HOLD.total_seconds() / 3
                continue
            hold.lose()
            if not stopped.is_set():
                log.error("history_hold_lost", extra={"table_uuid": self.table_uuid})
            return

    @contextmanager
    def held(self, work: HistoryWork) -> Generator[Hold]:
        """Hold the table's history while the block runs. The hold can be lost meanwhile: see `Hold.lost`.

        Raises:
            HistoryFencedError: Other work holds the table. The block did not run.
            HistoryEndedError: The table has no row any more. The block did not run.
            ServiceUnavailableError: The catalog's database did not answer. The block did not run.
        """
        asked = monotonic()
        hold = Hold(token=self.take(work))
        stopped = threading.Event()
        span = trace.get_current_span()

        def keep_in_this_trace() -> None:
            # Of the caller's context the thread takes the span alone. With the request's commit mark, a renewal after the
            # request's deadline would be refused and the hold lost, while the work under it still runs.
            with trace.use_span(span, record_exception=False, set_status_on_exception=False):
                self._keep(hold, stopped, asked=asked)

        keeper = threading.Thread(target=keep_in_this_trace, name=f"history-hold-{self.table_uuid}", daemon=True)
        keeper.start()
        try:
            yield hold
        finally:
            stopped.set()
            keeper.join(timeout=HOLD.total_seconds() / 3)
            self.release(hold.token)
