"""The drift repair's claim on a namespace's row while it judges whether the namespace stands ([[LH-635]]).

The ghost door ends the grants of a namespace no index records, and it reads the indexes with no lock: a door that took
a standing namespace's index row away and put it back around that read would make the namespace read as gone. So the
door first owes the step ``judge`` on the row of every namespace it judges (``rask.governed_objects``), in one
transaction, and reads the evidence only once that has committed. While the step is owed, no door can take a namespace's
index row away and put it back:

- a recoverable drop, and a recoverable cascade marking the namespaces beneath it, marks each row dropped before it
  removes an index row, and its mark lands only on a row owing nothing (``trashing.mark_dropped``): it answers 409
  (``ConcurrentModificationError``, code 14) and removes nothing;
- an undrop claims only a dropped row (``trashing.claim_undrop``), and a claimed row is live: it answers 409 and writes
  nothing. Its give-back, the catalog's settling of a drop or an undrop (``settle``, ``withdraw_drop``,
  ``withdraw_step``) and the trash's release and expiry (``claim_release``) each act only on a row owing their own step;
- a destroying drop, a Restrict drop and a create's Overwrite remove an index row for good: the namespace never comes
  back under its uuid, which only the catalog mints, so judging it gone is true;
- a protection, a cascade's fence and a label write no index row. A label's attach and removal on a claimed namespace
  answer 409 (``object_labels``), so no label lands on a row the claim wrote; a protection or a fence written meanwhile
  makes the row another door's, which the claim's withdrawal clears of the step and leaves standing.

So an index read taken after the claim committed and before it is withdrawn sees every standing namespace it claimed,
and one it does not see is gone. A claim does not land where its row is dropped or owes another step: the namespace is
then kept, with that reason.

A refused door is retryable: the claim stands for one ghost request, and at most :data:`request_lease.LEASE` where its
request stopped, when the catalog's timer withdraws it (:func:`withdraw_lapsed`) exactly as the request would, and ends
nothing. A claim the timer withdrew is never acted on, and the row, not a clock, is what makes that so: a ghost
namespace's ending begins by deleting its row only while this request's claim still holds it (:func:`end_claimed`),
and ends nothing else where that deletes nothing. The request also stops acting :data:`HELD` after its claim
committed, a margin short of the lease, and judges no namespace a ghost on evidence read past it.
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
#: The step the ghost door owes on a namespace's row while it judges it.
STEP: Final = "judge"
#: Marks a row the claim itself wrote, which its withdrawal deletes while no other door has written to it.
_INSERTED: Final = frozendict(inserted=True)
#: How long a request acts on its claims: a margin short of the lease, so it has stopped before the timer may withdraw
#: them.
HELD: Final = request_lease.LEASE - timedelta(minutes=1)


class Claimed(BaseModel):
    """What one claim found: the namespaces it holds, why it holds none of the others, and how long it may act on them."""

    model_config = ConfigDict(frozen=True)

    claimed: frozenset[str]
    #: Why each namespace the claim does not hold is kept, by uuid.
    kept: dict[str, str]
    #: How long the request may act on what it holds, on the database's clock.
    held_for: timedelta


async def claim(session: AsyncSession, namespace_uuids: Collection[str], *, by: str) -> Claimed:
    """Owe :data:`STEP` on the row of each of ``namespace_uuids`` for the request ``by``, writing a bare row where a
    namespace has none; what landed. One statement, its rows in uuid order, the order a recoverable drop's mark takes
    namespace rows in too (``trashing.mark_dropped``) and a withdrawal locks them in (:func:`_withdrawal`), so claims,
    marks and withdrawals lock these rows in one order and do not deadlock over them. A deadlock the database still ends
    (over rows another statement locks in its own order) is the fault every door answers, 500, and maintenance's drift
    repair asks again on its next tick.

    It lands on a namespace's row that is live and owes nothing, and on none that is dropped or owes a step: a recoverable
    drop keeps the namespace for its undrop, and a step owed is its request's or the catalog's timer's to finish.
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
    """Lock the row of the namespace ``namespace_uuid`` for the rest of ``session``'s transaction, only where the request
    ``by``'s claim still holds it; whether it does. While the lock is held neither the catalog's timer's withdrawal nor
    any door can change the row, so what the transaction does on the claim's word stands on it."""
    held = and_(
        col(Row.object_uuid) == uuids.UUID(namespace_uuid),
        col(Row.kind) == "namespace",
        col(Row.owed_step) == STEP,
        col(Row.owed_by) == by,
    )
    found = await session.exec(select(Row.object_uuid).where(held).with_for_update())
    return found.first() is not None


async def end_claimed(session: AsyncSession, namespace_uuid: str, *, by: str) -> bool:
    """Delete the row of the namespace ``namespace_uuid`` only while the request ``by``'s claim still holds it; whether
    it did. The row is the arbiter of a ghost's ending: a claim the catalog's timer withdrew, or one the request never
    held, deletes nothing, and the request then ends nothing of the namespace. Its labels go with the row."""
    held = and_(
        col(Row.object_uuid) == uuids.UUID(namespace_uuid),
        col(Row.kind) == "namespace",
        col(Row.owed_step) == STEP,
        col(Row.owed_by) == by,
    )
    done = await session.exec(delete(Row).where(held).returning(col(Row.object_uuid)))
    return done.first() is not None


async def withdraw(session: AsyncSession, *, by: str) -> set[str]:
    """Withdraw every claim the request ``by`` holds; the uuids withdrawn. One statement (:func:`_withdrawal`)."""
    return await _withdrawal(session, and_(col(Row.owed_step) == STEP, col(Row.owed_by) == by), limit=None)


async def withdraw_lapsed(session: AsyncSession, *, limit: int) -> set[str]:
    """Withdraw up to ``limit`` claims held past :data:`request_lease.LEASE`, as their requests would have; the uuids
    withdrawn. A request that stopped (its pod ended, or it was cancelled before its own withdrawal ran) left them, and
    it acts on none past :data:`HELD`, so withdrawing one ends nothing and leaves its row as the request would."""
    lapsed = and_(col(Row.owed_step) == STEP, col(Row.owed_since) < func.statement_timestamp() - request_lease.LEASE)
    return await _withdrawal(session, lapsed, limit=limit)


async def _withdrawal(session: AsyncSession, held: ColumnElement[bool], *, limit: int | None) -> set[str]:
    """Withdraw each claim ``held`` names, in one statement: the row a claim wrote is deleted while it is still bare (no
    protection, no cascade's fence, no label), and every other row it holds is cleared of the step and left exactly as
    it was otherwise. A door that wrote to the row meanwhile made it its own, so it stays, cleared. The rows are locked
    first, in uuid order (``SELECT ... ORDER BY object_uuid FOR UPDATE``), the order a claim and a recoverable drop's
    mark take them in, before the delete and the update touch them."""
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
