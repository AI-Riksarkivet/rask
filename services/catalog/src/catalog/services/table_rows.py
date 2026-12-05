"""The catalog's writes of a table's row: the claim a door takes on a location, and each step a change of the table's
name owes on the row (ADR 0230 §1, §2, §10).

ONE TABLE PER LOCATION, AND NONE BENEATH ANOTHER. A claim is taken in a transaction that first takes an advisory lock on
a key for each prefix of every path it claims, sorted and deduplicated, so two transactions holding overlapping sets take
them in one order and cannot deadlock: exclusive (``pg_advisory_xact_lock``) on each path it claims, shared
(``pg_advisory_xact_lock_shared``) on each path strictly above one. Two overlapping paths always meet on the shorter
one's key, since the shorter path is a prefix of the longer, and there one of them holds it exclusively, so they wait
for each other; two claims in one bucket that do not overlap share only their ancestors' keys, and do not. Then one
statement asks whether any row's path, or any data
directory, equals, contains or lies beneath a claimed path; at READ COMMITTED a statement takes its snapshot after the
lock wait, so it sees what a transaction that held an overlapping key committed. A path beneath ``p`` is one in
``[p/, p0)``: the columns compare by code point (``COLLATE "C"``), which in UTF-8 is byte order, and ``0`` is the byte
after ``/``; ``LIKE`` is not used, since a ``%`` or ``\\`` in a path is part of a name. The unique index on the path
backstops the equal case.

A CHANGE OF A NAME IS A STEP OWED ON THE ROW. ``__manifest`` holds the names (ADR 0230 §2), so a door that changes one
writes its step on the row (:func:`mark`) before its first ``__manifest`` call and clears it (:func:`settle`) or ends the
row (:func:`end`) in a second statement after its last, each landing only on the row in the state the door read. While
a step is owed no other step starts on the table; a request that stops leaves the step to the catalog's
``catalog-owed-steps`` timer, which settles it on what ``__manifest`` shows.
"""

import hashlib
import uuid as uuids
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, and_, delete, func, literal, not_, or_, update
from sqlalchemy import select as core_select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.types import Text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.row_locks import waiting_at_most
from lakehouse.records.governed_objects import GovernedObjectRow as Row
from lakehouse.records.table_rows import DataDirectoryRow, TableRow, claimed_path, table_row


__all__ = [
    "LocationHeldError",
    "add_directories",
    "claim",
    "end",
    "hand_over",
    "left_owed",
    "mark",
    "postpone",
    "prefixes",
    "remove_directories",
    "settle",
    "take_declared",
    "take_over",
    "withdraw",
]

#: Separates the claim's lock keys from any other advisory lock the catalog's database is asked for.
_LOCK_DOMAIN: Final = b"rask.location-claim\x00"

type ClaimingStep = Literal["create", "register"]
type NameStep = Literal["rename", "deregister"]
#: An owed step's start once its request handed it over: before any lease the catalog waits out.
_LEASE_PASSED: Final = datetime(1970, 1, 1, tzinfo=UTC)
#: Every step a change of a live table's name owes; the trash's steps are `catalog.services.trashing`'s.
_NAME_STEPS: Final = ("create", "register", "rename", "deregister")
#: The key a create's detail holds once its request is withdrawing it: dropping the declared name its first write failed in.
WITHDRAWING: Final = "withdrawing"


class LocationHeldError(Exception):
    """Another table holds the location, a location containing it, or one beneath it."""

    def __init__(self, path: str, holder: str) -> None:
        super().__init__(f"location {path!r} overlaps the location of table {holder!r}")
        self.path = path
        self.holder = holder


def prefixes(path: str) -> list[str]:
    """Each path ``path`` lies at or beneath, itself last: ``a/b/c`` is beneath ``a`` and ``a/b``."""
    segments = path.split("/")
    return ["/".join(segments[: end + 1]) for end in range(len(segments))]


def _lock_key(prefix: str) -> int:
    # The same key on every replica and version: Python's `hash` is salted per process, and Postgres's `hashtext` is not
    # promised stable across major versions.
    return int.from_bytes(hashlib.blake2b(_LOCK_DOMAIN + prefix.encode(), digest_size=8).digest(), "big", signed=True)


def _overlapping(column: Any, path: str) -> ColumnElement[bool]:  # noqa: ANN401 — a C-collated text column of either table
    """``column`` equals ``path``, contains it, or lies beneath it."""
    beneath = and_(column >= path + "/", column < path + "0")
    return or_(column == func.any(literal(prefixes(path), ARRAY(Text))), beneath)


async def _hold_prefixes(session: AsyncSession, paths: Iterable[str]) -> None:
    """Take the lock of every prefix of ``paths``, in one order on every replica: exclusive on each of ``paths``, shared on
    each prefix above one.

    Raises:
        ConcurrentModificationError: Another claim held one past the wait.
    """
    claimed = set(paths)
    exclusive = {_lock_key(each) for each in claimed}
    keys = exclusive | {_lock_key(prefix) for each in claimed for prefix in prefixes(each)}
    connection = await session.connection()
    for lock in sorted(keys):
        taking = func.pg_advisory_xact_lock if lock in exclusive else func.pg_advisory_xact_lock_shared
        await connection.execute(core_select(taking(lock)))


async def _holder_of(session: AsyncSession, paths: Iterable[str], *, besides: uuids.UUID) -> str | None:
    """The name of a table other than ``besides`` whose location or data directory overlaps one of ``paths``."""
    connection = await session.connection()
    for path in paths:
        by_location = core_select(col(Row.name)).where(_overlapping(col(Row.claimed_path), path), col(Row.object_uuid) != besides)
        by_directory = (
            core_select(col(Row.name))
            .join(DataDirectoryRow, col(DataDirectoryRow.object_uuid) == col(Row.object_uuid))
            .where(_overlapping(col(DataDirectoryRow.path), path), col(Row.object_uuid) != besides)
        )
        held = (await connection.execute(by_location.union_all(by_directory).limit(1))).first()
        if held is not None:
            return held[0]
    return None


async def claim(
    session: AsyncSession,
    location: str,
    *,
    table_uuid: str,
    name: str,
    laid_out: bool,
    step: ClaimingStep,
    by: str,
    directories: Collection[str] = (),
) -> TableRow:
    """Make the table ``table_uuid``, a uuid its request minted, the one holder of ``location`` and of its data
    ``directories``, owing ``step`` to the request ``by``; the row it then has.

    Raises:
        LocationHeldError: Another table holds ``location`` or one of ``directories``, a location containing one, or
            one beneath one.
        ConcurrentModificationError: Another claim held an overlapping lock past the wait.
    """
    key = uuids.UUID(table_uuid)
    path = claimed_path(location)
    held_paths = [path, *sorted({claimed_path(directory) for directory in directories} - {path})]
    async with waiting_at_most(session, what=f"the location {path!r}"):
        await _hold_prefixes(session, held_paths)
        holder = await _holder_of(session, held_paths, besides=key)
        if holder is not None:
            raise LocationHeldError(path, holder)
        inserted = (
            insert(Row)
            .values(
                object_uuid=key,
                kind="table",
                claimed_path=path,
                name=name,
                catalog_laid_out=laid_out,
                owed_step=step,
                owed_by=by,
                owed_since=func.clock_timestamp(),
            )
            .returning(Row)
        )
        row = (await session.exec(inserted)).scalars().one()
        if held_paths[1:]:
            await session.exec(insert(DataDirectoryRow).values([{"path": each, "object_uuid": key} for each in held_paths[1:]]))
    return table_row(row)


async def hold_unidentified(session: AsyncSession, location: str, *, table_uuid: str, name: str, by: str) -> TableRow | None:
    """Hold ``location`` for the deregister of the table no row identifies there, under a row of its own, ``table_uuid``,
    owing the step to the request ``by``; ``None`` where a row holds that path already ([[LH-534]]).

    Only the path itself is compared, under the locks a claim takes, so a claim of the path waiting on them is refused
    while the row stands: the name may resolve to bytes within another table's location, and detaching it deletes none
    of them.

    Raises:
        ConcurrentModificationError: Another claim held an overlapping lock past the wait.
    """
    path = claimed_path(location)
    async with waiting_at_most(session, what=f"the location {path!r}"):
        await _hold_prefixes(session, [path])
        inserted = (
            insert(Row)
            .values(
                object_uuid=uuids.UUID(table_uuid),
                kind="table",
                claimed_path=path,
                name=name,
                catalog_laid_out=False,
                owed_step="deregister",
                owed_by=by,
                owed_since=func.clock_timestamp(),
            )
            .on_conflict_do_nothing(index_elements=[col(Row.claimed_path)])
            .returning(Row)
        )
        row = (await session.exec(inserted)).scalars().first()
    return table_row(row) if row is not None else None


async def add_directories(session: AsyncSession, table_uuid: str, directories: Collection[str]) -> None:
    """Claim further data ``directories`` for the standing table ``table_uuid``, as :func:`claim` claims its first.

    Raises:
        LocationHeldError: Another table holds one, a location containing one, or one beneath one.
        ConcurrentModificationError: Another claim held an overlapping lock past the wait.
    """
    key = uuids.UUID(table_uuid)
    paths = sorted({claimed_path(directory) for directory in directories})
    if not paths:
        return
    async with waiting_at_most(session, what=f"the data directory {paths[0]!r}"):
        await _hold_prefixes(session, paths)
        holder = await _holder_of(session, paths, besides=key)
        if holder is not None:
            raise LocationHeldError(paths[0], holder)
        await session.exec(insert(DataDirectoryRow).values([{"path": each, "object_uuid": key} for each in paths]).on_conflict_do_nothing())


async def remove_directories(session: AsyncSession, table_uuid: str, directories: Collection[str]) -> None:
    """Give up the table ``table_uuid``'s claims on ``directories``: the undo of :func:`add_directories` for a write that
    failed. A directory another table holds is not touched."""
    paths = sorted({claimed_path(directory) for directory in directories})
    if paths:
        owned = and_(col(DataDirectoryRow.object_uuid) == uuids.UUID(table_uuid), col(DataDirectoryRow.path).in_(paths))
        await session.exec(delete(DataDirectoryRow).where(owned))


async def take_declared(session: AsyncSession, *, table_uuid: str, by: str) -> TableRow | None:
    """Owe the first write of the declared table ``table_uuid`` to the request ``by``; the row it then has, or ``None``
    where it is not a live table owing nothing or another create.

    A create step another request owes is taken over: two creates of one declared table both write into its location,
    Lance's create commit lands one of them, and whichever comes second answers the conflict without ending the row. A
    create its request is withdrawing (:func:`withdraw`) is not: that request is dropping the declared name.
    """
    taken = (
        update(Row)
        .where(
            col(Row.object_uuid) == uuids.UUID(table_uuid),
            col(Row.dropped_at).is_(None),
            or_(col(Row.owed_step).is_(None), and_(col(Row.owed_step) == "create", not_(_withdrawing()))),
        )
        .values(owed_step="create", owed_by=by, owed_since=func.clock_timestamp())
        .returning(Row)
    )
    row = (await session.exec(taken)).scalars().first()
    return table_row(row) if row is not None else None


async def mark(session: AsyncSession, read: TableRow, *, step: NameStep, by: str, detail: dict[str, Any] | None = None) -> TableRow | None:
    """Owe ``step`` on the live table ``read`` is the row of to the request ``by``, where the row is as the door read it:
    at its revision, with nothing owed. The row it marked, its revision moved; ``None`` where the row is not so (another
    step is owed, the table was renamed, dropped, undropped or ended), which the door answers as a concurrent change."""
    marked = (
        update(Row)
        .where(
            col(Row.object_uuid) == uuids.UUID(read.uuid),
            col(Row.revision) == read.revision,
            col(Row.owed_step).is_(None),
            col(Row.dropped_at).is_(None),
        )
        .values(owed_step=step, owed_by=by, owed_since=func.clock_timestamp(), owed_detail=detail, revision=col(Row.revision) + 1)
        .returning(Row)
    )
    row = (await session.exec(marked)).scalars().first()
    return table_row(row) if row is not None else None


def _withdrawing() -> ColumnElement[bool]:
    """Whether the create a row owes is being withdrawn; a row whose step recorded nothing is not (``NULL @> …`` is
    ``NULL``, never false)."""
    return and_(col(Row.owed_detail).is_not(None), col(Row.owed_detail).contains({WITHDRAWING: True}))


async def withdraw(session: AsyncSession, *, table_uuid: str, by: str) -> bool:
    """Mark the create the request ``by`` owes on the table ``table_uuid`` as withdrawn, its lease begun again; whether
    ``by`` still owed it. Once marked, no retried create takes the step over (:func:`take_declared`) and the catalog
    settles it by undoing the table, never as declared, so the request may drop the name it declared."""
    done = await session.exec(
        update(Row)
        .where(_owed(table_uuid, step="create", by=by))
        .values(owed_detail={WITHDRAWING: True}, owed_since=func.clock_timestamp())
        .returning(col(Row.object_uuid))
    )
    return done.scalars().first() is not None


def _owed(table_uuid: str, *, step: str, by: str) -> ColumnElement[bool]:
    return and_(col(Row.object_uuid) == uuids.UUID(table_uuid), col(Row.owed_step) == step, col(Row.owed_by) == by)


async def settle(session: AsyncSession, *, table_uuid: str, step: str, by: str, name: str | None = None) -> bool:
    """Clear the ``step`` the request ``by`` owes on the table ``table_uuid``, holding it under ``name`` from now on where
    one is given (a rename's end), its revision moved; whether ``by`` still owed it. A step the catalog settled meanwhile
    is left as the catalog left it."""
    values: dict[str, Any] = {"owed_step": None, "owed_by": None, "owed_since": None, "owed_detail": None}
    if name is not None:
        values |= {"name": name, "revision": col(Row.revision) + 1}
    done = await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(**values).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def record(session: AsyncSession, *, table_uuid: str, step: str, by: str, detail: dict[str, Any]) -> bool:
    """Record ``detail`` beside the ``step`` the request ``by`` owes on the table ``table_uuid``, in place of what it held;
    whether ``by`` still owed it."""
    done = await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(owed_detail=detail).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def owed_detail(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> dict[str, Any] | None:
    """What the request ``by`` recorded beside the ``step`` it owes on the table ``table_uuid``; ``None`` where it recorded
    nothing or no longer owes it."""
    found = await session.exec(select(Row.owed_detail).where(_owed(table_uuid, step=step, by=by)))
    return found.first()


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[TableRow]:
    """At most ``limit`` live tables owed a change of their name for longer than ``older_than``, the longest owed first:
    past it the request that marked the step has stopped, and the step is the catalog's to settle."""
    stale = and_(col(Row.owed_step).in_(_NAME_STEPS), col(Row.owed_since) < func.statement_timestamp() - older_than)
    found = await session.exec(select(Row).where(stale).order_by(col(Row.owed_since), col(Row.object_uuid)).limit(limit))
    return [table_row(row) for row in found.all()]


async def take_over(session: AsyncSession, row: TableRow, *, older_than: timedelta, by: str) -> TableRow | None:
    """Take the step ``row`` was read owed into the catalog's hands as ``by``, where the one that owes it still does and
    its lease has passed (a step its request handed over has); the row as taken, or ``None`` where the step was settled,
    ended, withdrawn or taken by another since the read. Once taken, nothing its request writes on the row lands (its settle, record, withdrawal and end each
    name it), save a retried create taking a create step over (:func:`take_declared`), whose own settle then misses. The
    step's lease begins again, so no other tick takes it while this one judges and acts; a tick that cannot settle it
    hands it back (:func:`postpone`)."""
    taken = await session.exec(
        update(Row)
        .where(
            _owed(row.uuid, step=str(row.owed_step), by=str(row.owed_by)),
            col(Row.owed_since) < func.statement_timestamp() - older_than,
        )
        .values(owed_by=by, owed_since=func.clock_timestamp())
        .returning(Row)
    )
    found = taken.scalars().first()
    return None if found is None else table_row(found)


async def postpone(session: AsyncSession, row: TableRow, *, older_than: timedelta) -> None:
    """Leave the step ``row`` was read owed for the next tick, behind every step owed as long, so a step the catalog
    cannot settle yet keeps none of the others waiting."""
    owed = _owed(row.uuid, step=str(row.owed_step), by=str(row.owed_by))
    await session.exec(update(Row).where(owed).values(owed_since=func.clock_timestamp() - older_than))


async def hand_over(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> None:
    """Hand the ``step`` the request ``by`` owes on the table ``table_uuid`` to the catalog at once: a request that fails
    after its mark acts no further, so the step need not wait out the lease a stopped request is given."""
    await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(owed_since=_LEASE_PASSED))


async def end(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> bool:
    """End the table ``table_uuid``'s row, and with it its data directories' claims, where the request ``by`` still owes
    ``step`` on it; whether it did."""
    done = await session.exec(delete(Row).where(_owed(table_uuid, step=step, by=by)).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None
