"""Who may change a table's history right now: a reclaim that deletes its versions, or a writer of its tags and branches ([[LH-308]]).

LANCE READS A TABLE'S REFS ONCE PER RECLAIM. ``cleanup_old_versions`` lists the referenced branches and the tags when it
starts and deletes against that listing (``rust/lance/src/dataset/cleanup.rs:472-511`` at v13.0.0), and
``lance_docs/lance/guide/tags_and_branches.md:102-103`` and ``:324-328`` promise only that a tagged version is exempt and that cleanup keeps a
branch's files. Nothing in Lance orders a ref written meanwhile with the reclaim. Measured on pylance 13.0.0 with a tag
or branch created on version 2 a few milliseconds into ``cleanup_old_versions(older_than=0)`` on a local store: the tag
named a deleted version in 20 of 60 races, and the branch could not be read in 9 of 60.

SO THE TWO NEVER OVERLAP ON ONE TABLE. Each holds the table's history first (:class:`TableHistory`): one row of
``rask.history_holds`` a hold (revision 0039, ADR 0230 §4), under the table's row in ``rask.governed_objects``, keyed by
the table's uuid (ADR 0173 §8). Two reclaims share it, and so do two ref writes, since what the hold closes is a ref
written while a reclaim runs; a holder whose kind excludes the take's (``_EXCLUSIVE``, and the paragraphs below)
refuses it (:class:`HistoryFencedError`), and the caller answers 409 or leaves its work for the next tick.

A TAKE IS ONE SHORT TRANSACTION behind a lock named by the table (``pg_advisory_xact_lock``, ADR 0230 §10): it deletes
the table's lapsed holds, reads the rest, judges them, and inserts its own. Two takers insert two different rows, so
without the lock neither would see the other under READ COMMITTED and both would be admitted; with it, the second
reads after the first commits. A renewal needs no lock: it extends only a hold still live on the database's clock, and a
take deletes only a hold lapsed on it, so on one row the two exclude each other whichever commits first. A take after
the table's row is gone is refused by the foreign key (:class:`HistoryEndedError`), and the table's ending deletes every
hold with its row, so a branch step can never write under a table about to lose its own row.

A BRANCH CREATE HOLDS IT ALONE ([[LH-413]]). Lance joins a branch name onto ``tree/`` verbatim and keeps each ref in its own
file (``lance_docs/lance/format/table/branch_tag.md`` § Branch Dataset Layout, § Branch Metadata Path), so ``a`` and
``a/b`` are two keys no conditional write on a ref can make collide, while ``a/b``'s files would lie inside ``a``'s. The
catalog refuses such a pair at create, judging the table's branch listing; :attr:`HistoryWork.BRANCH` is the one kind
that excludes its own, so two creates on one table take turns and each judges a listing no other create changes
before it commits.

HIDDEN-BRANCH WORK HOLDS IT ALONE ([[LH-619]]). A branch a recoverable delete hid is deleted for good, or brought back,
by the catalog's timer, by an erasure and by a deregister, each a step of several store writes and row updates that
writes a branch's reference file and deletes the catalog's tag on its cut point: a reclaim listing the refs between the
two would find the cut point pinned by neither. :attr:`HistoryWork.HIDDEN` therefore excludes every other holder, its own
kind included, so those steps run one at a time on a table and alone.

A HOLD IS KEPT FOR AS LONG AS ITS WORK RUNS ([[LH-575]]). A reclaim can run longer than one :data:`HOLD` (maintenance
ends a pass's replica only at twice its 1,800 s bound), and a hold that ran out under it would admit a tag on a version
it is deleting, so :meth:`TableHistory.held` renews its hold every third of :data:`HOLD` while its block runs. The
renewal is a write to the database and the work's deletes are signed on the store, so the two can fail apart: a renewal
the database does not answer is tried again every :data:`RENEWAL_RETRY` until it lands or the hold's end passes, so a
hold outlives any outage shorter than what it has left, and a hold that is gone sets :attr:`Hold.lost`, which a holder
reads before each destructive step it can stop at. A holder that crashed renews nothing, so it fences the table for at
most :data:`HOLD` after its last renewal. Every hold is stamped and judged on the database's clock
(``clock_timestamp()``), never a pod's, so a holder's lapse does not depend on two pods' clocks agreeing.

Every method of :class:`TableHistory` is BLOCKING IO, run on the database's own loop; callers threadpool it.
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
from typing import Final

import psycopg
from pydantic import BaseModel, ConfigDict, PrivateAttr, SkipValidation
from sqlalchemy import Column, DateTime, ForeignKey, Text, Uuid, func, literal, text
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


#: How long a take, and each renewal of it, holds the table's history: three renewal intervals, and short enough that a
#: holder that crashed does not keep a table's refs, or its reclaim, waiting long.
HOLD: Final = timedelta(minutes=15)

#: How soon a renewal the database did not answer is tried again: often enough that an outage shorter than what the hold
#: has left (ten minutes at least) costs it nothing.
RENEWAL_RETRY: Final = timedelta(seconds=5)

#: How long a take waits for the lock of its table, which another take or the table's ending holds for one short
#: transaction.
_LOCK_WAIT: Final = text("SET LOCAL lock_timeout = '10s'")
#: The lock of one table's holds, held until the take's transaction ends.
_TABLE_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
#: Separates the keys of this lock from every other key the catalog's database is asked for.
_LOCK_KEY: Final = "rask.history:"
#: The server's answer to a wait the lock timeout ended.
_LOCK_NOT_AVAILABLE: Final = "55P03"
#: The server's answer to a hold whose table's row is gone.
_NO_TABLE_ROW: Final = "23503"
#: The server's answer to a transaction it ended to break a deadlock.
_DEADLOCK: Final = "40P01"


class HistoryWork(StrEnum):
    """What a holder does to the table's history."""

    #: Deletes versions: ``cleanup_old_versions`` in any of its callers.
    RECLAIM = "reclaim"
    #: Writes a tag or moves a branch's ref, each of which pins a version against a reclaim.
    REFS = "refs"
    #: Creates a branch: ref work no other branch create may share, since each judges the branch names the table holds.
    BRANCH = "branch"
    #: Deletes for good, or brings back, a branch a recoverable delete hid: it holds the history alone.
    HIDDEN = "hidden"


#: Each pair of kinds that never hold the history together; a pair of one kind is a kind that excludes its own. Every
#: other pair shares it: two reclaims, two ref writes, and a ref write and a branch create.
_EXCLUSIVE: Final = frozenset(
    {
        frozenset({HistoryWork.RECLAIM, HistoryWork.REFS}),
        frozenset({HistoryWork.RECLAIM, HistoryWork.BRANCH}),
        frozenset({HistoryWork.BRANCH}),
        *(frozenset({HistoryWork.HIDDEN, work}) for work in HistoryWork),
    }
)


def _excludes(held: HistoryWork, work: HistoryWork) -> bool:
    """Whether a holder doing ``held`` refuses a take for ``work``."""
    return frozenset({held, work}) in _EXCLUSIVE


class HistoryFencedError(Exception):
    """The table's history is held by work that excludes this take's, or the take could not be judged in time."""


class HistoryEndedError(HistoryFencedError):
    """The table's row is gone: it ended, and its history is held by nobody again."""


class HistoryHoldRow(SQLModel, table=True):
    """One hold of a table's history, shaped as revision 0039 creates it."""

    __tablename__ = "history_holds"
    __table_args__ = ({"schema": SCHEMA},)

    token: uuids.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False))
    work: HistoryWork = Field(sa_column=Column(Text(collation="C"), nullable=False))
    held_by: str | None = Field(default=None, sa_column=Column(Text, nullable=False, server_default=func.current_setting("application_name")))
    taken_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


def _sqlstate(exc: sa_exc.DBAPIError) -> str | None:
    return exc.orig.sqlstate if isinstance(exc.orig, psycopg.Error) else None


async def _take(session: AsyncSession, table_uuid: uuids.UUID, work: HistoryWork, *, hold: timedelta) -> uuids.UUID:
    """Judge the table's holds and add one for ``work``, in ``session``'s transaction, behind the table's lock."""
    connection = await session.connection()
    try:
        await connection.execute(_LOCK_WAIT)
        await connection.execute(_TABLE_LOCK, {"key": f"{_LOCK_KEY}{table_uuid}"})
        await session.exec(delete(HistoryHoldRow).where(col(HistoryHoldRow.table_uuid) == table_uuid, col(HistoryHoldRow.expires_at) <= func.clock_timestamp()))
        # Read whatever their expiry: a hold that lapsed since the delete counts as live, which refuses at worst.
        held = (await session.exec(select(HistoryHoldRow).where(col(HistoryHoldRow.table_uuid) == table_uuid))).all()
        if other := next((row for row in held if _excludes(HistoryWork(row.work), work)), None):
            raise HistoryFencedError(
                f"a {other.work} holds this table's history until {other.expires_at.isoformat()}, so no {work} may start; retry once it ends"
            )
        token = uuids.uuid4()
        # One reading of the database's clock stamps both ends, so the hold lasts exactly `hold`.
        now = (await session.exec(select(func.clock_timestamp()))).one()
        await session.exec(
            insert(HistoryHoldRow).values(token=literal(token, Uuid), table_uuid=literal(table_uuid, Uuid), work=str(work), taken_at=now, expires_at=now + hold)
        )
    except sa_exc.DBAPIError as exc:
        if (state := _sqlstate(exc)) == _LOCK_NOT_AVAILABLE:
            raise HistoryFencedError(f"another take of this table's history held its lock past the wait, so no {work} may start; retry") from exc
        if state == _DEADLOCK:
            # A take deleting a lapsed hold and the table's ending deleting the same row by its cascade, each waiting on
            # the other: the server ends one, and a take tried again judges the table as the ending left it.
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
    return None if row is None else (HistoryWork(row[0]), row[1], bool(row[2]))


async def _table_stands(session: AsyncSession, table_uuid: uuids.UUID) -> bool:
    """Whether the table's row stands, which every hold of its history hangs from."""
    return (await session.exec(select(literal(True)).where(col(GovernedObjectRow.object_uuid) == table_uuid))).first() is not None


class Hold(BaseModel):
    """One hold :meth:`TableHistory.held` keeps while its block runs: whether it is gone (:attr:`lost`)."""

    model_config = ConfigDict(frozen=True)

    token: str
    _lost: threading.Event = PrivateAttr(default_factory=threading.Event)

    @property
    def lost(self) -> bool:
        """Whether the hold is gone: its renewal found it lapsed, or could not reach the database before it lapsed. Work
        that stops here deletes nothing more without the table's history held."""
        return self._lost.is_set()


class TableHistory(BaseModel):
    """One table's history holds: the catalog's database they are rows of, and the table's uuid."""

    # `arbitrary_types_allowed` for `database`: a pool is no pydantic type.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    database: SkipValidation[Database]
    table_uuid: str

    def take(self, work: HistoryWork) -> str:
        """Hold the table's history for ``work``; the token :meth:`release` ends the hold with.

        Raises:
            HistoryFencedError: Work that excludes ``work`` holds it, or another take held the table's lock past the wait.
            HistoryEndedError: The table's row is gone.
            ServiceUnavailableError: The catalog's database did not answer; nothing is held.
            InternalError: The database refused the take; nothing is held.
        """
        token = self.database.file_blocking(partial(_take, table_uuid=uuids.UUID(self.table_uuid), work=work, hold=HOLD))
        return token.hex

    def renew(self, token: str) -> bool:
        """Hold the table's history for :data:`HOLD` more from the database's clock now, under the take ``token`` names;
        ``False`` when that take holds it no longer.

        A hold already past its end is not renewed: another take may have been admitted since, judged without it, and
        only a fresh take may hold the table again.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
            InternalError: The database refused the renewal.
        """
        return self.database.file_blocking(partial(_renew, token=uuids.UUID(token), hold=HOLD))

    def release(self, token: str) -> None:
        """End the hold ``token`` names. Never raises: a hold this cannot end lapses after :data:`HOLD`."""
        try:
            released = self.database.file_blocking(partial(_release, token=uuids.UUID(token)))
        except Exception as exc:  # noqa: BLE001 — a release runs in a `finally`, and must not replace the work's own outcome
            log.warning("history_hold_not_released", extra={"table_uuid": self.table_uuid, "reason": f"{type(exc).__name__}: {exc}"[:300]})
            return
        if released is None:
            # Gone with the table's row, as the holder's own ending of the table leaves it, or lapsed and deleted by a
            # later take, which is worth a warning.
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

    def _keep(self, token: str, lost: threading.Event, stopped: threading.Event, *, asked: float) -> None:
        """Renew the hold ``token`` names every third of :data:`HOLD` until ``stopped`` is set. Never raises: a renewal the database does
        not answer is tried again every :data:`RENEWAL_RETRY` until the hold's end, judged on this process's monotonic
        clock from the start of the take (``asked``) or of the last renewal that landed, which is never later than the
        database's; a hold that is gone, or whose end passed unrenewed, is lost, logged."""
        ends = asked + HOLD.total_seconds()
        wait = HOLD.total_seconds() / 3
        while not stopped.wait(wait):
            started = monotonic()
            try:
                held = self.renew(token)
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
            lost.set()
            if not stopped.is_set():
                log.error("history_hold_lost", extra={"table_uuid": self.table_uuid})
            return

    @contextmanager
    def held(self, work: HistoryWork) -> Generator[Hold]:
        """The table's history held for ``work`` while the block runs, the hold renewed for as long as it runs.

        The renewals stop before the release, waiting at most one renewal interval for one in flight: a renewal landing
        after the release finds no row, and renews nothing.

        Raises:
            HistoryFencedError: Work that excludes ``work`` holds it; the block did not run.
            HistoryEndedError: The table's row is gone; the block did not run.
            ServiceUnavailableError: The catalog's database did not answer the take; the block did not run.
        """
        asked = monotonic()
        hold = Hold(token=self.take(work))
        stopped = threading.Event()
        keeper = threading.Thread(
            target=self._keep, args=(hold.token, hold._lost, stopped), kwargs={"asked": asked}, name=f"history-hold-{self.table_uuid}", daemon=True
        )
        keeper.start()
        try:
            yield hold
        finally:
            stopped.set()
            keeper.join(timeout=HOLD.total_seconds() / 3)
            self.release(hold.token)
