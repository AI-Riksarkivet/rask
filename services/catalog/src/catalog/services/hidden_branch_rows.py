"""The rows of deleted branches that can still be restored (`rask.hidden_branches`).

Deleting a Lance branch destroys every commit made on it. Within a grace period the catalog hides the branch instead: it
removes the reference file (`_refs/branches/<name>.json`), after which Lance lists and opens the branch no more, and
keeps the file's text in the row. While the row stands, a tag (`tag_of`) pins the version the branch was cut from, since
a cleanup of the parent would otherwise delete files the hidden branch reads.

Hiding, restoring and purging change the object store, so each writes its step to the row first (`owed_step`) and clears
it, or deletes the row, afterwards. The branch-trash timer (`catalog.api.branch_trash`) settles a step that a stopped
request left.
"""

import hashlib
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

from lance_namespace import ConcurrentModificationError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, Text, and_, any_, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import HiddenBranchRow, HiddenStep
from lakehouse.lancekit.branch_layout import HIDDEN_BRANCH_TAG_PREFIX
from lakehouse.records.governed_objects import hold_standing


__all__ = [
    "HiddenBranch",
    "claim_restore",
    "due",
    "end",
    "get",
    "left_owed",
    "new_request",
    "of_table",
    "owe_hide",
    "settle_step",
    "tag_of",
    "take_over_for_purge",
    "take_over_owed",
]

Row: Final = HiddenBranchRow


class HiddenBranch(BaseModel):
    """A deleted branch that can be restored until its deadline."""

    model_config = ConfigDict(frozen=True)

    table_uuid: str
    name: str
    #: The table's location, which a rename does not change.
    location: str
    #: The text of the reference file, which a restore writes back unchanged.
    reference: str
    #: Where the branch was cut from, `None` for main.
    parent_branch: str | None
    #: The version it was cut from, which `tag` pins.
    parent_version: int
    #: Lance's identifier of the branch, which tells it from a later branch of the same name.
    identifier: str | None
    tag: str
    dropped_by: str
    dropped_at: datetime
    #: When the branch is deleted for good.
    deadline: datetime
    #: A step a request has started and not finished.
    owed_step: HiddenStep | None = None

    def past_deadline(self, now: datetime) -> bool:
        return now >= self.deadline

    @property
    def settled(self) -> bool:
        """Whether no step is under way, so that a restore may claim the row."""
        return self.owed_step is None


def new_request() -> str:
    """A token for one request, so that it cannot end a step another request has taken over."""
    return uuid.uuid4().hex


def tag_of(name: str) -> str:
    """The tag that pins the version the branch `name` was cut from while it is hidden."""
    return f"{HIDDEN_BRANCH_TAG_PREFIX}{hashlib.sha256(name.encode()).hexdigest()[:32]}"


def _of(row: HiddenBranchRow) -> HiddenBranch:
    return HiddenBranch.model_validate({**row.model_dump(), "table_uuid": str(row.table_uuid)})


def _key(table_uuid: str, name: str) -> ColumnElement[bool]:
    return and_(col(Row.table_uuid) == uuid.UUID(table_uuid), col(Row.name) == name)


def _owed(step: HiddenStep, by: str) -> dict[str, object]:
    return {"owed_step": step, "owed_by": by, "owed_since": func.clock_timestamp()}


_SETTLED: Final = frozendict(owed_step=None, owed_by=None, owed_since=None)


async def owe_hide(session: AsyncSession, hidden: HiddenBranch, *, by: str) -> bool:
    """Write the row of a branch about to be hidden. Call it before writing the tag and removing the reference file.

    Returns:
        False where the branch already has a row in another state, and the hide must not go ahead. A row that an
        unfinished hide left is taken over.

    Raises:
        ConcurrentModificationError: The table is gone.
    """
    if not await hold_standing(session, uuid.UUID(hidden.table_uuid)):
        raise ConcurrentModificationError(f"the table of branch {hidden.name!r} was removed while the branch was deleted; describe the table and retry")
    values = hidden.model_dump(exclude={"table_uuid", "owed_step"}) | {"table_uuid": uuid.UUID(hidden.table_uuid)} | _owed("hide", by)
    written = insert(Row).values(**values)
    replaced = {name: written.excluded[name] for name in values if name not in ("table_uuid", "name")}
    done = await session.exec(
        written.on_conflict_do_update(index_elements=["table_uuid", "name"], set_=replaced, where=col(Row.owed_step) == "hide").returning(col(Row.name))
    )
    return done.scalars().first() is not None


async def settle_step(session: AsyncSession, table_uuid: str, name: str, *, step: HiddenStep, by: str) -> bool:
    """Clear the `step` the request `by` owes the branch. False where that request no longer owed it."""
    owed = and_(_key(table_uuid, name), col(Row.owed_step) == step, col(Row.owed_by) == by)
    done = await session.exec(update(Row).where(owed).values(**_SETTLED).returning(col(Row.name)))
    return done.scalars().first() is not None


async def end(session: AsyncSession, table_uuid: str, name: str, *, by: str) -> bool:
    """Delete the branch's row, after the request `by` restored, purged or unhid it. False where it no longer held the row."""
    done = await session.exec(delete(Row).where(_key(table_uuid, name), col(Row.owed_by) == by).returning(col(Row.name)))
    return done.scalars().first() is not None


async def get(session: AsyncSession, table_uuid: str, name: str) -> HiddenBranch | None:
    """The hidden branch `name` of the table, or `None`."""
    found = await session.exec(select(Row).where(_key(table_uuid, name)))
    row = found.first()
    return None if row is None else _of(row)


async def of_table(session: AsyncSession, table_uuid: str) -> list[HiddenBranch]:
    """Every hidden branch of the table, ordered by name."""
    found = await session.exec(select(Row).where(col(Row.table_uuid) == uuid.UUID(table_uuid)).order_by(col(Row.name)))
    return [_of(row) for row in found.all()]


async def claim_restore(session: AsyncSession, table_uuid: str, names: Sequence[str], *, by: str, now: datetime) -> list[HiddenBranch]:
    """Claim branches for a restore, and return those claimed: the ones with no step under way and a deadline after `now`."""
    claimable = and_(
        col(Row.table_uuid) == uuid.UUID(table_uuid),
        col(Row.name) == any_(literal(list(names), ARRAY(Text))),
        col(Row.owed_step).is_(None),
        col(Row.deadline) > now,
    )
    claimed = await session.exec(update(Row).where(claimable).values(**_owed("restore", by)).returning(Row))
    return [_of(row) for row in claimed.scalars().all()]


async def take_over_for_purge(session: AsyncSession, table_uuid: str, name: str, *, by: str) -> HiddenBranch | None:
    """Claim the branch's row for a purge, or return `None` where there is no row or it owes a hide.

    The caller must hold the table's history: that is what shows that a purge or restore the row still owes was left by a
    stopped request and may be taken over. A caller settles an owed hide first.
    """
    purgeable = and_(_key(table_uuid, name), or_(col(Row.owed_step).is_(None), col(Row.owed_step).in_(("purge", "restore"))))
    held = await session.exec(update(Row).where(purgeable).values(**_owed("purge", by)).returning(Row))
    row = held.scalars().first()
    return None if row is None else _of(row)


async def take_over_owed(session: AsyncSession, table_uuid: str, name: str, *, step: HiddenStep, by: str) -> HiddenBranch | None:
    """Take over the `step` another request left, or return `None` where the row no longer owes it."""
    owed = and_(_key(table_uuid, name), col(Row.owed_step) == step)
    held = await session.exec(update(Row).where(owed).values(**_owed(step, by)).returning(Row))
    row = held.scalars().first()
    return None if row is None else _of(row)


async def due(session: AsyncSession, *, now: datetime, limit: int) -> list[HiddenBranch]:
    """At most `limit` branches past their deadline with no step under way, the longest due first.

    Of one deadline the longest name comes first, so that a branch nested in another is deleted before it.
    """
    found = await session.exec(
        select(Row)
        .where(col(Row.owed_step).is_(None), col(Row.deadline) <= now)
        .order_by(col(Row.deadline), func.char_length(col(Row.name)).desc())
        .limit(limit)
    )
    return [_of(row) for row in found.all()]


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[HiddenBranch]:
    """At most `limit` branches that have owed a step for longer than `older_than`, the oldest first."""
    # The index on the owed rows bounds the scan only for a time that is stable within the statement, which
    # `clock_timestamp` is not.
    found = await session.exec(
        select(Row)
        .where(col(Row.owed_step).is_not(None), col(Row.owed_since) <= func.statement_timestamp() - older_than)
        .order_by(col(Row.owed_since))
        .limit(limit)
    )
    return [_of(row) for row in found.all()]
