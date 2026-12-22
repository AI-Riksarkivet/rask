"""The claim that keeps a namespace in place while a grant repair finds out whether it still exists.

The repair revokes the grants of a namespace that no index records, and it reads the indexes without a lock. A drop
followed by an undrop around that read would make a live namespace look gone. So the repair first claims the namespace's
row, by owing the step `judge` on it, and reads only once that has committed. Drops to the trash and undrops act only on a
row that owes no other step, so they are refused with a 409 meanwhile. The repair of a lost link claims the row too, so that
there is one to lock (`catalog.api.authz.link_repair`).

A claim is trusted by its row and not by a clock: ending a namespace deletes its row only while the claim still stands
(`end_claimed`), and nothing else may be ended when that deletes nothing. The catalog's timer withdraws the claims of a
request that stopped.
"""

import uuid as uuids
from collections.abc import Collection
from datetime import timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, Uuid, and_, any_, exists, func, literal, null, union_all
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import LabelRow
from catalog.services import request_lease
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = ["HELD", "STEP", "Claimed", "claim", "end_claimed", "hold_claimed", "withdraw", "withdraw_lapsed"]

Row: Final = GovernedObjectRow
#: The step that a claim owes on a namespace's row.
STEP: Final = "judge"
#: Marks a row that the claim itself wrote.
_INSERTED: Final = frozendict(inserted=True)
#: How long a request may act on its claims. It ends before the lease, after which the timer may withdraw them.
HELD: Final = request_lease.LEASE - timedelta(minutes=1)


class Claimed(BaseModel):
    """The result of a claim, by the namespaces' uuids."""

    model_config = ConfigDict(frozen=True)

    claimed: frozenset[str]
    #: Why each of the others could not be claimed. Its grants must be kept.
    kept: dict[str, str]
    #: How much of `HELD` is left.
    held_for: timedelta


async def claim(session: AsyncSession, namespace_uuids: Collection[str], *, by: str) -> Claimed:
    """Claim namespaces for the request `by`. One that is in the trash, or whose row owes a step, is not claimed.

    A namespace without a row gets one. The rows are taken in the order of their uuids, as `trashing.mark_dropped` and a
    withdrawal take them, so that these do not deadlock.
    """
    keys = sorted({uuids.UUID(each) for each in namespace_uuids})
    if not keys:
        return Claimed(claimed=frozenset(), kept={}, held_for=HELD)
    now = func.now()
    written = insert(Row).values(
        [{"object_uuid": key, "kind": "namespace", "owed_step": STEP, "owed_by": by, "owed_since": now, "owed_detail": dict(_INSERTED)} for key in keys]
    )
    free = and_(col(Row.kind) == "namespace", col(Row.dropped_at).is_(None), col(Row.owed_step).is_(None))
    done = await session.exec(
        written.on_conflict_do_update(
            index_elements=["object_uuid"],
            set_={"owed_step": STEP, "owed_by": by, "owed_since": now, "owed_detail": null()},
            where=free,
        ).returning(col(Row.object_uuid))
    )
    claimed = frozenset(str(each) for each in done.scalars().all())
    unclaimed = [key for key in keys if str(key) not in claimed]
    kept: dict[str, str] = {}
    if unclaimed:
        found = await session.exec(select(Row.object_uuid, Row.kind, Row.dropped_at, Row.owed_step).where(_among(unclaimed)))
        held = {str(key): (kind, dropped_at is not None, step) for key, kind, dropped_at, step in found.all()}
        kept = {str(key): _why_kept(held.get(str(key))) for key in unclaimed}
    left = (await session.exec(select(now + HELD - func.clock_timestamp()))).one()
    return Claimed(claimed=claimed, kept=kept, held_for=left)


def _why_kept(row: tuple[str, bool, str | None] | None) -> str:
    match row:
        case None:
            return "its row went while the drift repair claimed it; the next request judges it"
        case ("namespace", _, "judge"):
            return "another drift repair request is judging it"
        case ("namespace", _, str() as step):
            return f"a request owes the namespace's {step} on its row: its door, or the catalog's timer, is completing it"
        case ("namespace", True, None):
            return "a trash record keeps the namespace for its undrop"
        case ("namespace", False, None):
            return "its row changed while the drift repair claimed it; the next request judges it"
        case (kind, _, _):
            return f"its uuid holds a {kind}'s row, not a namespace's"


async def hold_claimed(session: AsyncSession, namespace_uuid: str, *, by: str) -> bool:
    """Whether the claim of `by` still stands. If so, the row stays locked, and the claim with it, until the transaction ends."""
    held = and_(
        col(Row.object_uuid) == uuids.UUID(namespace_uuid),
        col(Row.kind) == "namespace",
        col(Row.owed_step) == STEP,
        col(Row.owed_by) == by,
    )
    found = await session.exec(select(Row.object_uuid).where(held).with_for_update())
    return found.first() is not None


async def end_claimed(session: AsyncSession, namespace_uuid: str, *, by: str) -> bool:
    """Delete the namespace's row, and its labels with it, if the claim of `by` still stands, and answer whether it did.

    On `False` the caller must not end anything else of the namespace.
    """
    held = and_(
        col(Row.object_uuid) == uuids.UUID(namespace_uuid),
        col(Row.kind) == "namespace",
        col(Row.owed_step) == STEP,
        col(Row.owed_by) == by,
    )
    done = await session.exec(delete(Row).where(held).returning(col(Row.object_uuid)))
    return done.first() is not None


async def withdraw(session: AsyncSession, *, by: str) -> set[str]:
    """Withdraw every claim of the request `by`, and answer the uuids. Safe to call again."""
    return await _withdrawal(session, and_(col(Row.owed_step) == STEP, col(Row.owed_by) == by), limit=None)


async def withdraw_lapsed(session: AsyncSession, *, limit: int) -> set[str]:
    """Withdraw at most `limit` claims older than `request_lease.LEASE`, whose requests stopped, and answer the uuids."""
    lapsed = and_(col(Row.owed_step) == STEP, col(Row.owed_since) < func.statement_timestamp() - request_lease.LEASE)
    return await _withdrawal(session, lapsed, limit=limit)


async def _withdrawal(session: AsyncSession, held: ColumnElement[bool], *, limit: int | None) -> set[str]:
    """Clear the step from each row that `held` selects, and delete a row that the claim wrote and nobody has used since."""
    due_rows = select(Row.object_uuid).where(held).order_by(col(Row.object_uuid))
    due = (due_rows.limit(limit) if limit is not None else due_rows).with_for_update().cte("due")
    among_due = and_(col(Row.object_uuid).in_(select(due.c.object_uuid)), held)
    bare = and_(
        col(Row.owed_detail).contains(dict(_INSERTED)),
        col(Row.protected).is_(False),
        col(Row.cascade_fence).is_(None),
        ~exists().where(col(LabelRow.object_uuid) == col(Row.object_uuid)),
    )
    gone = delete(Row).where(among_due, bare).returning(col(Row.object_uuid)).cte("gone")
    cleared = (
        update(Row)
        .where(among_due, col(Row.object_uuid).not_in(select(gone.c.object_uuid)))
        .values(owed_step=None, owed_by=None, owed_since=None, owed_detail=None)
        .returning(col(Row.object_uuid))
        .cte("cleared")
    )
    withdrawn = union_all(select(gone.c.object_uuid), select(cleared.c.object_uuid)).subquery("withdrawn")
    done = await session.exec(select(withdrawn.c.object_uuid))
    return {str(each) for each in done.all()}


def _among(keys: Collection[uuids.UUID]) -> ColumnElement[bool]:
    return col(Row.object_uuid) == any_(literal(list(keys), ARRAY(Uuid)))
