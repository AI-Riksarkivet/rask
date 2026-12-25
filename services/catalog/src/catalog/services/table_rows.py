"""A table's row: the claim it holds on its location, and the step a change of its name owes (ADR 0230 §1, §2).

No table's location or data directory may equal, contain or lie beneath another table's. A change of a name is marked on
the row before the first `__manifest` call and settled after the last. While a step is owed no other step starts on the
table, and one its request abandons is settled by the `catalog-owed-steps` timer.
"""

import hashlib
import uuid as uuids
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from lance_namespace import ConcurrentModificationError
from sqlalchemy import ColumnElement, Uuid, and_, any_, delete, func, literal, not_, or_, text, true, update
from sqlalchemy import select as core_select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.types import Text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.row_locks import waiting_at_most
from lakehouse.records.governed_objects import GovernedObjectRow as Row
from lakehouse.records.governed_objects import hold_standing
from lakehouse.records.table_rows import DataDirectoryRow, TableRow, claimed_path, table_row


__all__ = [
    "LocationHeldError",
    "add_directories",
    "claim",
    "end",
    "hand_over",
    "hold_as_read",
    "left_owed",
    "mark",
    "only_protected",
    "postpone",
    "prefixes",
    "remove_directories",
    "settle",
    "standing_beneath",
    "staying_among",
    "take_declared",
    "take_over",
    "withdraw",
]

#: Keeps the claim's lock keys apart from the other advisory locks taken on this database.
_LOCK_DOMAIN: Final = b"rask.location-claim\x00"
#: Takes the locks in key order: Postgres evaluates a volatile select list after the sort of its ORDER BY.
_TAKE_LOCKS: Final = text(
    "SELECT CASE WHEN exclusive THEN pg_advisory_xact_lock(key) ELSE pg_advisory_xact_lock_shared(key) END"
    " FROM unnest(CAST(:keys AS bigint[]), CAST(:exclusive AS boolean[])) AS held(key, exclusive) ORDER BY key"
)

type ClaimingStep = Literal["create", "register"]
type NameStep = Literal["rename", "deregister"]
#: The start given to a step its request hands over, so that its lease has already passed.
_LEASE_PASSED: Final = datetime(1970, 1, 1, tzinfo=UTC)
#: The steps of a live table's name. Those of the trash belong to `catalog.services.trashing`.
NAME_STEPS: Final[tuple[ClaimingStep | NameStep, ...]] = ("create", "register", "rename", "deregister")
#: The key in a create's detail that says its request is dropping the name it declared, because the first write failed.
WITHDRAWING: Final = "withdrawing"


class LocationHeldError(Exception):
    """Another table holds the location, a location containing it, or one beneath it."""

    def __init__(self, path: str, holder: str) -> None:
        super().__init__(f"location {path!r} overlaps the location of table {holder!r}")
        self.path = path
        self.holder = holder


def prefixes(path: str) -> list[str]:
    """Each path that `path` lies at or beneath, itself last: `a`, `a/b` and `a/b/c` for `a/b/c`."""
    segments = path.split("/")
    return ["/".join(segments[: end + 1]) for end in range(len(segments))]


def _lock_key(prefix: str) -> int:
    # Every replica must compute the same key: `hash` is salted per process, and Postgres does not promise that `hashtext`
    # is stable across major versions.
    return int.from_bytes(hashlib.blake2b(_LOCK_DOMAIN + prefix.encode(), digest_size=8).digest(), "big", signed=True)


def _overlapping(column: Any, path: str) -> ColumnElement[bool]:  # noqa: ANN401 — a C-collated text column of either table
    """`column` equals `path`, contains it, or lies beneath it."""
    # A path beneath `p` sorts in `[p/, p0)`, since the column compares by byte and `0` is the byte after `/`. `LIKE` would
    # read a `%` or a backslash in a path as a pattern.
    beneath = and_(column >= path + "/", column < path + "0")
    return or_(column == func.any(literal(prefixes(path), ARRAY(Text))), beneath)


async def _hold_prefixes(session: AsyncSession, paths: Iterable[str]) -> None:
    """Lock every prefix of `paths` until the transaction ends: exclusively each of `paths`, shared each prefix above one.

    Two overlapping claims meet on the shorter path's key, which one of them holds exclusively, so they wait for each
    other. Claims that do not overlap share only their ancestors' keys and do not wait. The one order in which every
    replica takes the keys keeps two claims from deadlocking.

    Raises:
        ConcurrentModificationError: Another claim held one past the wait.
    """
    claimed = set(paths)
    exclusive = {_lock_key(each) for each in claimed}
    keys = sorted(exclusive | {_lock_key(prefix) for each in claimed for prefix in prefixes(each)})
    connection = await session.connection()
    await connection.execute(_TAKE_LOCKS, {"keys": keys, "exclusive": [key in exclusive for key in keys]})


async def _require_none_overlaps(session: AsyncSession, paths: Iterable[str], *, besides: uuids.UUID) -> None:
    """Refuse the first of `paths` that overlaps a location or data directory of a table other than `besides`.

    Call it once the locks are held, in a statement of its own: at READ COMMITTED that statement's snapshot is taken after
    the wait, so it sees the claim it waited for.

    Raises:
        LocationHeldError: Another table holds one.
    """
    connection = await session.connection()
    for path in paths:
        by_location = core_select(col(Row.name)).where(_overlapping(col(Row.claimed_path), path), col(Row.object_uuid) != besides)
        by_directory = (
            core_select(col(Row.name))
            .join(DataDirectoryRow, col(DataDirectoryRow.object_uuid) == col(Row.object_uuid))
            .where(_overlapping(col(DataDirectoryRow.path), path), col(Row.object_uuid) != besides)
        )
        holder = (await connection.execute(by_location.union_all(by_directory).limit(1))).scalar()
        if holder is not None:
            raise LocationHeldError(path, holder)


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
    """Create the row of the new table `table_uuid`, holding `location` and `directories` and owing `step` to request `by`.

    Raises:
        LocationHeldError: `location` or one of `directories` overlaps what another table holds.
        ConcurrentModificationError: Another claim held an overlapping lock past the wait.
    """
    key = uuids.UUID(table_uuid)
    path = claimed_path(location)
    held_paths = [path, *sorted({claimed_path(directory) for directory in directories} - {path})]
    async with waiting_at_most(session, what=f"the location {path!r}"):
        await _hold_prefixes(session, held_paths)
        await _require_none_overlaps(session, held_paths, besides=key)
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
    """Hold `location` under a new row while request `by` deregisters a table there that has no row.

    `None` when a row holds that path already. A location that only overlaps another table's is accepted, since a
    deregister deletes no bytes.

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
    """Claim more data `directories` for the existing table `table_uuid`; one it holds already is left as it is.

    Raises:
        LocationHeldError: One overlaps what another table holds.
        ConcurrentModificationError: Another claim held an overlapping lock past the wait, or the table is gone.
    """
    key = uuids.UUID(table_uuid)
    paths = sorted({claimed_path(directory) for directory in directories})
    if not paths:
        return
    async with waiting_at_most(session, what=f"the data directory {paths[0]!r}"):
        await _hold_prefixes(session, paths)
        await _require_none_overlaps(session, paths, besides=key)
        if not await hold_standing(session, key):
            raise ConcurrentModificationError(f"the table {table_uuid} was removed while a data directory was claimed for it; describe the table and retry")
        await session.exec(insert(DataDirectoryRow).values([{"path": each, "object_uuid": key} for each in paths]).on_conflict_do_nothing())


async def remove_directories(session: AsyncSession, table_uuid: str, directories: Collection[str]) -> None:
    """Give up the claims of the table `table_uuid` on `directories`; one another table holds is left alone."""
    paths = sorted({claimed_path(directory) for directory in directories})
    if paths:
        owned = and_(col(DataDirectoryRow.object_uuid) == uuids.UUID(table_uuid), col(DataDirectoryRow.path).in_(paths))
        await session.exec(delete(DataDirectoryRow).where(owned))


async def take_declared(session: AsyncSession, *, table_uuid: str, by: str) -> TableRow | None:
    """Owe the first write of the declared table `table_uuid` to the request `by`; `None` when it cannot be taken.

    A create another request owes is taken over. Both then write into the location, one write lands, and the other answers
    a conflict without ending the row. A create being withdrawn is not taken, because its request is dropping the name.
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


def _as_read(read: TableRow) -> ColumnElement[bool]:
    """The live row of `read`, still at its revision and owing nothing."""
    return and_(col(Row.object_uuid) == uuids.UUID(read.uuid), col(Row.revision) == read.revision, col(Row.owed_step).is_(None), col(Row.dropped_at).is_(None))


async def mark(session: AsyncSession, read: TableRow, *, step: NameStep, by: str, force: bool, detail: dict[str, Any] | None = None) -> TableRow | None:
    """Owe `step` on a live table to the request `by`, if its row is still at the revision of `read` and owes nothing.

    `None` when the row has changed since, or is protected and `force` is not set. `only_protected` tells the two apart.
    Protecting a table does not move its revision, so it must stay one statement with the protection in its condition: the
    database then decides whether the step or the protection comes first.
    """
    marked = (
        update(Row)
        .where(_as_read(read), true() if force else col(Row.protected).is_(False))
        .values(owed_step=step, owed_by=by, owed_since=func.clock_timestamp(), owed_detail=detail, revision=col(Row.revision) + 1)
        .returning(Row)
    )
    row = (await session.exec(marked)).scalars().first()
    return table_row(row) if row is not None else None


async def hold_as_read(session: AsyncSession, read: TableRow) -> bool:
    """Whether the table is live, owes nothing and has not changed since `read`.

    If so, its row stays locked until the transaction ends, so no step of its name and no drop of it begins before then.
    """
    held = await session.exec(select(col(Row.object_uuid)).where(_as_read(read)).with_for_update())
    return held.first() is not None


async def only_protected(session: AsyncSession, read: TableRow) -> bool:
    """Whether protection alone refused a `mark`: the row is as it was read, and protected."""
    armed = await session.exec(select(col(Row.object_uuid)).where(_as_read(read), col(Row.protected)))
    return armed.first() is not None


def _withdrawing() -> ColumnElement[bool]:
    """Whether the create a row owes is being withdrawn."""
    # The null check is needed because `NULL @> x` is NULL, whose negation would match no row.
    return and_(col(Row.owed_detail).is_not(None), col(Row.owed_detail).contains({WITHDRAWING: True}))


async def withdraw(session: AsyncSession, *, table_uuid: str, by: str) -> bool:
    """Mark the create the request `by` owes as being withdrawn and restart its lease; whether `by` still owed it.

    Call it before dropping the declared name. Once marked, no other create takes the step over, and the timer settles it
    by undoing the table.
    """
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
    """Clear the `step` the request `by` owes, giving the table `name` when one is passed; whether `by` still owed it."""
    values: dict[str, Any] = {"owed_step": None, "owed_by": None, "owed_since": None, "owed_detail": None}
    if name is not None:
        values |= {"name": name, "revision": col(Row.revision) + 1}
    done = await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(**values).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def record(session: AsyncSession, *, table_uuid: str, step: str, by: str, detail: dict[str, Any]) -> bool:
    """Replace the detail kept with the `step` the request `by` owes; whether `by` still owed it."""
    done = await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(owed_detail=detail).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None


async def owed_detail(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> dict[str, Any] | None:
    """The detail kept with the `step` the request `by` owes; `None` when there is none or `by` no longer owes it."""
    found = await session.exec(select(Row.owed_detail).where(_owed(table_uuid, step=step, by=by)))
    return found.first()


async def staying_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of `object_uuids` are in the trash, or are tables with a row that owes no `deregister`, read in one query."""
    held = col(Row.object_uuid) == any_(literal([uuids.UUID(each) for each in object_uuids], ARRAY(Uuid)))
    staying = or_(col(Row.dropped_at).is_not(None), and_(col(Row.kind) == "table", col(Row.owed_step).is_distinct_from("deregister")))
    found = await session.exec(select(Row.object_uuid).where(held, staying))
    return {str(each) for each in found.all()}


async def standing_beneath(session: AsyncSession, canonical_id: str) -> list[TableRow]:
    """The tables beneath `canonical_id` that are not in the trash and owe no step, by name."""
    name = col(Row.name)
    # `%` is the character after `$`, so this is every name that begins with `<canonical_id>$`.
    beneath = and_(name >= f"{canonical_id}$", name < f"{canonical_id}%")
    standing = and_(col(Row.kind) == "table", col(Row.dropped_at).is_(None), col(Row.owed_step).is_(None))
    found = await session.exec(select(Row).where(standing, beneath).order_by(name))
    return [table_row(row) for row in found.all()]


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[TableRow]:
    """At most `limit` tables whose name step has been owed for longer than `older_than`, the longest owed first."""
    stale = and_(col(Row.owed_step).in_(NAME_STEPS), col(Row.owed_since) < func.statement_timestamp() - older_than)
    found = await session.exec(select(Row).where(stale).order_by(col(Row.owed_since), col(Row.object_uuid)).limit(limit))
    return [table_row(row) for row in found.all()]


async def take_over(session: AsyncSession, row: TableRow, *, older_than: timedelta, by: str) -> TableRow | None:
    """Move the step `row` owes from its request to `by`, if the lease has passed and the step has not changed since.

    `None` when it could not be taken. Once it is, the request's own settle, record, withdrawal and end no longer land. The
    lease starts again, so no other tick takes the step meanwhile. If `by` cannot settle it, call `postpone`.
    """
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
    """Leave the step `row` owes for the next tick, behind the others, so it does not keep them waiting."""
    owed = _owed(row.uuid, step=str(row.owed_step), by=str(row.owed_by))
    await session.exec(update(Row).where(owed).values(owed_since=func.clock_timestamp() - older_than))


async def hand_over(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> None:
    """Let the timer settle the `step` the request `by` owes without waiting out the lease; `by` must act no further."""
    await session.exec(update(Row).where(_owed(table_uuid, step=step, by=by)).values(owed_since=_LEASE_PASSED))


async def end(session: AsyncSession, *, table_uuid: str, step: str, by: str) -> bool:
    """Delete the table's row and its claims, if the request `by` still owes `step` on it; whether it did."""
    done = await session.exec(delete(Row).where(_owed(table_uuid, step=step, by=by)).returning(col(Row.object_uuid)))
    return done.scalars().first() is not None
