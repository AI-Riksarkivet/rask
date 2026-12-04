"""The branches a recoverable delete keeps hidden, rows of ``rask.hidden_branches`` (ADR 0230 §1, [[LH-429]], [[LH-619]]).

Deleting a Lance branch removes ``tree/<branch>/`` with every commit made on it, and recreating it where it was cut
restores none of them (measured on pylance 14.0.3). So where a grace period is in force a delete HIDES the branch
instead: the catalog takes its reference file away (``_refs/branches/<name>.json``,
``lance_docs/lance/format/table/branch_tag.md`` § Branch Metadata Path), so no listing names it, and keeps the file's own
bytes in a row here, a child of its table's row in ``rask.governed_objects``, so the table's ending deletes it in the same
statement. A restore puts the file back; the deadline deletes the branch for good.

A hidden branch's reference no longer holds the version it was cut from against the parent's cleanup: measured, a
cleanup of an overwritten parent then deletes files the branch reads, and the restored branch fails ``Not found``. So
the row names a tag (:func:`tag_of`) the catalog holds on that version for as long as the row stands: a cleanup removes
no tagged version (``lance_docs/lance/guide/tags_and_branches.md``: "To remove a version that has been tagged, you must
first delete the tag").

A hide, a restore and a purge each change the object store, which no transaction spans (ADR 0230 §10), so each writes its
step on the row first (``owed_step``), takes its steps in the store, and then clears the step or deletes the row. What a
request cut part-way leaves is a row still owing its step, which the catalog's branch-trash timer completes or undoes
(`catalog.api.branch_trash`). Whether a branch is hidden is therefore the row's answer where it owes nothing or owes its
purge, and the store's where a hide or a restore is in flight: hidden once the reference file is gone
(:func:`hidden_now`).

Every function but :func:`hidden_now` runs in the session its caller's one transaction holds.
"""

import hashlib
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, Text, and_, any_, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import branch_refs
from catalog.core.rows import HiddenBranchRow, HiddenStep
from lakehouse.records.governed_objects import GovernedObjectRow
from lakehouse.storage.options import StorageOptions


__all__ = [
    "TAG_PREFIX",
    "HiddenBranch",
    "claim_restore",
    "due",
    "end",
    "get",
    "hidden_now",
    "left_owed",
    "new_request",
    "of_table",
    "owe_hide",
    "settle_step",
    "tag_of",
    "take_over_for_purge",
    "take_over_owed",
]

#: The tags the catalog holds on the versions hidden branches were cut from; no door writes or deletes one for a caller.
TAG_PREFIX: Final = "rask.trash."

Row: Final = HiddenBranchRow


class HiddenBranch(BaseModel):
    """One branch a recoverable delete hid, as its row holds it."""

    model_config = ConfigDict(frozen=True)

    table_uuid: str
    name: str
    #: The table's own location, which the deadline's delete opens: a rename moves a name and never a location.
    location: str
    #: The reference file's own text, which a restore writes back unchanged.
    reference: str
    #: The ref the branch was cut from (``None`` for main) and the version on it, which :attr:`tag` holds.
    parent_branch: str | None
    parent_version: int
    #: The incarnation the branch was, as its listing named it.
    identifier: str | None
    tag: str
    dropped_by: str
    dropped_at: datetime
    #: When the branch is deleted for good, as the delete stamped it.
    deadline: datetime
    #: The step a request wrote before touching the store and has not finished.
    owed_step: HiddenStep | None = None

    def past_deadline(self, now: datetime) -> bool:
        """Whether the deadline has passed at ``now``."""
        return now >= self.deadline

    @property
    def settled(self) -> bool:
        """Whether no request owes the row a step: the branch is hidden and kept, and a restore may claim it."""
        return self.owed_step is None


def new_request() -> str:
    """Who owes a row its step: one request's own token, so a step another request took over is never ended by this one."""
    return uuid.uuid4().hex


def tag_of(name: str) -> str:
    """The tag the catalog holds on the version the branch ``name`` was cut from while it is hidden."""
    return f"{TAG_PREFIX}{hashlib.sha256(name.encode()).hexdigest()[:32]}"


def hidden_now(hidden: HiddenBranch, so: StorageOptions) -> bool:
    """Whether the branch ``hidden`` records is hidden now: its row owes nothing or owes its purge, or a hide or restore
    in flight has its reference file gone. BLOCKING IO where a step is in flight; callers threadpool it."""
    if hidden.owed_step in (None, "purge"):
        return True
    return not branch_refs.reference_stands(hidden.location, so, hidden.name)


def _of(row: HiddenBranchRow) -> HiddenBranch:
    return HiddenBranch.model_validate({**row.model_dump(), "table_uuid": str(row.table_uuid)})


def _key(table_uuid: str, name: str) -> ColumnElement[bool]:
    return and_(col(Row.table_uuid) == uuid.UUID(table_uuid), col(Row.name) == name)


def _owed(step: HiddenStep, by: str) -> dict[str, object]:
    return {"owed_step": step, "owed_by": by, "owed_since": func.clock_timestamp()}


_SETTLED: Final = frozendict(owed_step=None, owed_by=None, owed_since=None)


async def owe_hide(session: AsyncSession, hidden: HiddenBranch, *, by: str) -> bool:
    """Write ``hidden``'s row owing the hide ``by``, before its tag is written and its reference file taken away; whether
    it is written. A row a hide that died left is taken over; one that owes another step, or none, is left as it is, and
    the hide does not go ahead. The table's own row is written first where none stands, as its first protection does."""
    await session.exec(
        insert(GovernedObjectRow).values(object_uuid=uuid.UUID(hidden.table_uuid), kind="table").on_conflict_do_nothing(index_elements=["object_uuid"])
    )
    values = hidden.model_dump(exclude={"table_uuid", "owed_step"}) | {"table_uuid": uuid.UUID(hidden.table_uuid)} | _owed("hide", by)
    written = insert(Row).values(**values)
    replaced = {name: written.excluded[name] for name in values if name not in ("table_uuid", "name")}
    done = await session.exec(
        written.on_conflict_do_update(index_elements=["table_uuid", "name"], set_=replaced, where=col(Row.owed_step) == "hide").returning(col(Row.name))
    )
    return done.scalars().first() is not None


async def settle_step(session: AsyncSession, table_uuid: str, name: str, *, step: HiddenStep, by: str) -> bool:
    """Clear the ``step`` the request ``by`` owes the row of the branch ``name``; whether that request still owed it."""
    owed = and_(_key(table_uuid, name), col(Row.owed_step) == step, col(Row.owed_by) == by)
    done = await session.exec(update(Row).where(owed).values(**_SETTLED).returning(col(Row.name)))
    return done.scalars().first() is not None


async def end(session: AsyncSession, table_uuid: str, name: str, *, by: str) -> bool:
    """Delete the row of the branch ``name``, once the request ``by`` that owes it a step restored the branch, deleted it
    for good, or undid its hide; whether that request still held it."""
    done = await session.exec(delete(Row).where(_key(table_uuid, name), col(Row.owed_by) == by).returning(col(Row.name)))
    return done.scalars().first() is not None


async def get(session: AsyncSession, table_uuid: str, name: str) -> HiddenBranch | None:
    """The row of the branch ``name`` of the table ``table_uuid``, or ``None``."""
    found = await session.exec(select(Row).where(_key(table_uuid, name)))
    row = found.first()
    return None if row is None else _of(row)


async def of_table(session: AsyncSession, table_uuid: str) -> list[HiddenBranch]:
    """Every row of the table ``table_uuid``, by name."""
    found = await session.exec(select(Row).where(col(Row.table_uuid) == uuid.UUID(table_uuid)).order_by(col(Row.name)))
    return [_of(row) for row in found.all()]


async def claim_restore(session: AsyncSession, table_uuid: str, names: Sequence[str], *, by: str, now: datetime) -> list[HiddenBranch]:
    """Claim each of ``names`` for the restore ``by``, where its row owes nothing and its deadline has not passed at
    ``now``; what it claimed. One statement, whose condition is the claim's whole judgement."""
    claimable = and_(
        col(Row.table_uuid) == uuid.UUID(table_uuid),
        col(Row.name) == any_(literal(list(names), ARRAY(Text))),
        col(Row.owed_step).is_(None),
        col(Row.deadline) > now,
    )
    claimed = await session.exec(update(Row).where(claimable).values(**_owed("restore", by)).returning(Row))
    return [_of(row) for row in claimed.scalars().all()]


async def take_over_for_purge(session: AsyncSession, table_uuid: str, name: str, *, by: str) -> HiddenBranch | None:
    """Hold the row of the branch ``name`` for the purge ``by`` takes, where it owes nothing, a purge, or a restore a
    request left unfinished: the branch is hidden, or stands again with no request having answered that it does, and the
    purge alone decides what is deleted. ``None`` where it owes a hide, which its caller settles first, or where none stands. One statement, whose condition is the whole judgement: its caller holds the
    table's history against every other step on its refs, so a purge the row still owes is one a request cut part-way left."""
    purgeable = and_(_key(table_uuid, name), or_(col(Row.owed_step).is_(None), col(Row.owed_step).in_(("purge", "restore"))))
    held = await session.exec(update(Row).where(purgeable).values(**_owed("purge", by)).returning(Row))
    row = held.scalars().first()
    return None if row is None else _of(row)


async def take_over_owed(session: AsyncSession, table_uuid: str, name: str, *, step: HiddenStep, by: str) -> HiddenBranch | None:
    """Hold the row of the branch ``name`` for the request ``by``, where it still owes ``step``: the row, or ``None``
    where it owes another step or none. One statement, whose condition is the whole judgement."""
    owed = and_(_key(table_uuid, name), col(Row.owed_step) == step)
    held = await session.exec(update(Row).where(owed).values(**_owed(step, by)).returning(Row))
    row = held.scalars().first()
    return None if row is None else _of(row)


async def due(session: AsyncSession, *, now: datetime, limit: int) -> list[HiddenBranch]:
    """At most ``limit`` rows owing nothing whose deadline has passed at ``now``, the longest due first and, of one
    deadline, the longest name first: a branch nested in another is deleted before it, as the delete door removes them."""
    found = await session.exec(
        select(Row)
        .where(col(Row.owed_step).is_(None), col(Row.deadline) <= now)
        .order_by(col(Row.deadline), func.char_length(col(Row.name)).desc())
        .limit(limit)
    )
    return [_of(row) for row in found.all()]


async def left_owed(session: AsyncSession, *, older_than: timedelta, limit: int) -> list[HiddenBranch]:
    """At most ``limit`` rows owing a step for longer than ``older_than`` on the database's clock, the oldest first."""
    found = await session.exec(
        select(Row)
        .where(col(Row.owed_step).is_not(None), col(Row.owed_since) <= func.clock_timestamp() - older_than)
        .order_by(col(Row.owed_since))
        .limit(limit)
    )
    return [_of(row) for row in found.all()]
