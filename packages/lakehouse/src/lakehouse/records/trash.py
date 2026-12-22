"""The trash: what a drop keeps of a table or a namespace so that an undrop can restore it.

A recoverable drop leaves the table's bytes in place and marks its row in `rask.governed_objects` with a deadline. Past
the deadline the object is released (its grants revoked) and then purged (its bytes deleted). A dropped object's name is
free at once, so several trashed objects may have held the same name.

This module only reads. A deadline is judged by the database's clock (`TrashRecord.read_at`), so every process agrees on
whether it has passed.
"""

import uuid as uuids
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, Uuid, any_, func, literal, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.naming import ANONYMOUS
from lakehouse.records.governed_objects import GovernedObjectRow, OwedStep


__all__ = [
    "TrashKind",
    "TrashRecord",
    "awaiting_purge_among",
    "count_due_for_purge",
    "count_due_for_release",
    "due_for_purge",
    "due_for_release",
    "every",
    "get",
    "keeps",
    "kept_among",
    "named",
    "of_cascade",
    "page_beneath",
    "record",
    "under",
]

type TrashKind = Literal["table", "namespace"]

#: The character after `$`, which separates the segments of a canonical id: a name under `a` sorts in `[a$, a%)`.
_AFTER_SEPARATOR: Final = "%"


class TrashRecord(BaseModel):
    """What a drop kept of one table or namespace."""

    model_config = ConfigDict(frozen=True)

    kind: TrashKind
    #: The canonical id the object was dropped under.
    id: str
    uuid: str
    #: Where a table has its bytes, with no trailing slash; empty for a namespace and a table that was only declared.
    location: str = ""
    #: Whether the catalog chose a table's directory, or a registrar brought it.
    catalog_laid_out: bool = False
    dropped_by: str = ANONYMOUS
    dropped_at: datetime
    #: Until when an undrop restores the object.
    deadline: datetime
    #: A namespace's properties, their only copy. They include `rask.requires_run`, which only an admin may set: an undrop
    #: that lost them would let the namespace's owner shed the run rule.
    properties: dict[str, str] | None = None
    #: The uuid of the namespace the object was dropped from.
    namespace_uuid: str | None = None
    #: The uuid of the namespace whose recoverable cascade dropped the object. That namespace's own row carries it too.
    cascade: str | None = None
    #: Whether these are bytes a destroying drop left to delete, which no undrop restores.
    is_residue: bool = False
    #: The id of the drop that trashed the object.
    drop: str | None = None
    #: The step a request claimed the object for and has not confirmed, and that request. Until it is settled nothing else
    #: may restore, release or end the object.
    owed_step: OwedStep | None = None
    owed_by: str | None = None
    #: When the object's grants were revoked, past its deadline.
    released_at: datetime | None = None
    #: How many times the purge declined the object.
    refusals: int = 0
    #: The database's clock when the row was read.
    read_at: datetime

    @property
    def is_released(self) -> bool:
        """Whether the object's grants were revoked past its deadline."""
        return self.released_at is not None

    @property
    def expires_at(self) -> str:
        """The deadline as ISO 8601 text."""
        return self.deadline.isoformat()

    def past_deadline(self, *, now: datetime | None = None) -> bool:
        """Whether the grace period has ended, at `now` or else when the row was read. No undrop restores the object then."""
        return self.deadline <= (now or self.read_at)

    @property
    def is_restorable(self) -> bool:
        """Whether an undrop would restore the object, as the row was read.

        Ending its record then takes the undrop from whoever was promised it.
        """
        return not (self.is_residue or self.is_released or self.past_deadline())


def record(row: GovernedObjectRow, *, read_at: datetime) -> TrashRecord:
    """The trash that `row` holds, read at `read_at`.

    Raises:
        TypeError: The object of `row` is not in the trash.
    """
    if row.dropped_at is None or row.deadline is None or row.dropped_as is None:
        raise TypeError(f"the governed object {row.object_uuid} is not in the trash")
    return TrashRecord(
        kind=row.kind,
        id=row.dropped_as,
        uuid=str(row.object_uuid),
        location=(row.location or "").rstrip("/"),
        catalog_laid_out=bool(row.catalog_laid_out),
        dropped_by=row.dropped_by or ANONYMOUS,
        dropped_at=row.dropped_at,
        deadline=row.deadline,
        properties=row.properties,
        namespace_uuid=str(row.namespace_uuid) if row.namespace_uuid is not None else None,
        cascade=str(row.cascade) if row.cascade is not None else None,
        is_residue=row.residue,
        drop=row.drop_id,
        owed_step=row.owed_step,
        owed_by=row.owed_by,
        released_at=row.released_at,
        refusals=row.refusals,
        read_at=read_at,
    )


def _trashed() -> ColumnElement[bool]:
    return col(GovernedObjectRow.dropped_at).is_not(None)


async def _records(session: AsyncSession, *where: ColumnElement[bool], order: Sequence[Mapped[Any]] = (), limit: int | None = None) -> list[TrashRecord]:
    found = select(GovernedObjectRow, func.clock_timestamp()).where(_trashed(), *where).order_by(*order)
    rows = await session.exec(found.limit(limit) if limit is not None else found)
    return [record(row, read_at=read_at) for row, read_at in rows.all()]


async def get(session: AsyncSession, uuid: str, *, kind: TrashKind | None = None) -> TrashRecord | None:
    """The trashed object `uuid`, or `None` when it is not in the trash or not a `kind`."""
    of_kind = (col(GovernedObjectRow.kind) == kind,) if kind is not None else ()
    found = await _records(session, col(GovernedObjectRow.object_uuid) == uuids.UUID(uuid), *of_kind)
    return found[0] if found else None


async def keeps(session: AsyncSession, uuid: str) -> bool:
    """Whether the object `uuid` is in the trash."""
    kept = await session.exec(select(GovernedObjectRow.object_uuid).where(_trashed(), col(GovernedObjectRow.object_uuid) == uuids.UUID(uuid)))
    return kept.first() is not None


async def kept_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of `object_uuids` are in the trash, read in one query."""
    return await _trashed_among(session, object_uuids)


async def awaiting_purge_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of `object_uuids` a destroying drop left for the purge, read in one query."""
    return await _trashed_among(session, object_uuids, col(GovernedObjectRow.residue).is_(True))


async def _trashed_among(session: AsyncSession, object_uuids: Collection[str], *also: ColumnElement[bool]) -> set[str]:
    keys = {uuids.UUID(each): each for each in object_uuids}
    if not keys:
        return set()
    # One array, because a statement carries at most 65,535 parameters.
    kept = await session.exec(
        select(GovernedObjectRow.object_uuid).where(_trashed(), *also, col(GovernedObjectRow.object_uuid) == any_(literal(list(keys), ARRAY(Uuid))))
    )
    return {keys[key] for key in kept.all()}


async def of_uuids(session: AsyncSession, object_uuids: Collection[uuids.UUID]) -> list[TrashRecord]:
    """The trash of each of ``object_uuids`` a drop keeps, read in one query however many there are."""
    return await _records(session, col(GovernedObjectRow.object_uuid) == any_(literal(list(object_uuids), ARRAY(Uuid)))) if object_uuids else []


async def named(session: AsyncSession, canonical_id: str, *, kind: TrashKind) -> list[TrashRecord]:
    """Every trashed `kind` that was dropped under the name `canonical_id`, by uuid."""
    return await _records(
        session, col(GovernedObjectRow.dropped_as) == canonical_id, col(GovernedObjectRow.kind) == kind, order=[col(GovernedObjectRow.object_uuid)]
    )


async def of_cascade(session: AsyncSession, cascade: str, *, drop: str) -> list[TrashRecord]:
    """Everything the cascade `drop` of the namespace `cascade` dropped, that namespace included.

    Both are needed: a restored namespace keeps its uuid, and an earlier cascade of it may have left objects in the trash.
    """
    return await _records(session, (col(GovernedObjectRow.cascade) == uuids.UUID(cascade)) & (col(GovernedObjectRow.drop_id) == drop))


async def under(session: AsyncSession, canonical_id: str) -> list[TrashRecord]:
    """Every trashed object dropped under the name `canonical_id` or beneath it, by name and then uuid."""
    name = col(GovernedObjectRow.dropped_as)
    beneath = (name >= f"{canonical_id}$") & (name < f"{canonical_id}{_AFTER_SEPARATOR}")
    return await _records(session, (name == canonical_id) | beneath, order=[name, col(GovernedObjectRow.object_uuid)])


async def page_beneath(session: AsyncSession, canonical_id: str, *, after: tuple[str, uuids.UUID] | None, limit: int) -> list[TrashRecord]:
    """Up to `limit` trashed objects dropped under a name beneath `canonical_id`, by name and then uuid.

    `after` is the name and uuid of the last object of the previous page.
    """
    name, key = col(GovernedObjectRow.dropped_as), col(GovernedObjectRow.object_uuid)
    beneath = (name >= f"{canonical_id}$") & (name < f"{canonical_id}{_AFTER_SEPARATOR}")
    resumed = (tuple_(name, key) > tuple_(*after),) if after is not None else ()
    return await _records(session, beneath, *resumed, order=[name, key], limit=limit)


async def every(session: AsyncSession) -> list[TrashRecord]:
    """Every trashed object of the estate."""
    return await _records(session)


def _least_refused_first() -> list[Mapped[Any]]:
    return [col(GovernedObjectRow.refusals), col(GovernedObjectRow.deadline), col(GovernedObjectRow.object_uuid)]


def _due_for_release() -> list[ColumnElement[bool]]:
    return [
        col(GovernedObjectRow.released_at).is_(None),
        col(GovernedObjectRow.owed_step).is_(None),
        col(GovernedObjectRow.deadline) <= func.statement_timestamp(),
    ]


async def due_for_release(session: AsyncSession, *, limit: int, after: TrashRecord | None = None) -> list[TrashRecord]:
    """At most `limit` objects past their deadline that are not released and owe no step.

    The least refused come first, then the longest due, so an object that is refused every time does not hold up the
    others. `after` is the last object of the previous page.
    """
    behind = ()
    if after is not None:
        position = tuple_(col(GovernedObjectRow.refusals), col(GovernedObjectRow.deadline), col(GovernedObjectRow.object_uuid))
        behind = (position > tuple_(literal(after.refusals), literal(after.deadline), literal(uuids.UUID(after.uuid))),)
    return await _records(session, *_due_for_release(), *behind, order=_least_refused_first(), limit=limit)


async def count_due_for_release(session: AsyncSession) -> int:
    """How many objects `due_for_release` would return without a limit."""
    counted = await session.exec(select(func.count()).select_from(GovernedObjectRow).where(_trashed(), *_due_for_release()))
    return counted.one()


async def due_for_purge(session: AsyncSession, *, limit: int) -> list[TrashRecord]:
    """At most `limit` released objects, whose bytes may be deleted, in the order of `due_for_release`."""
    return await _records(session, col(GovernedObjectRow.released_at).is_not(None), order=_least_refused_first(), limit=limit)


async def count_due_for_purge(session: AsyncSession) -> int:
    """How many objects `due_for_purge` would return without a limit."""
    counted = await session.exec(select(func.count()).select_from(GovernedObjectRow).where(_trashed(), col(GovernedObjectRow.released_at).is_not(None)))
    return counted.one()
