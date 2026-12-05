"""The trash: what a drop keeps of a table or a namespace for an undrop, read from its row in the catalog's database
(``rask.governed_objects``, ADR 0230 §1).

Lance's time travel does not stand in for an undrop: ``restore_table`` rewinds a live table, and a drop leaves no version
to rewind to. So a recoverable drop deregisters the table, its bytes untouched, and marks its row dropped, with where the
bytes are and until when an undrop restores them. Past that deadline the drop is DropTable's, its data deleted
asynchronously (ADR 0146): maintenance asks the catalog to revoke the object's grants, which stamps the row released, and
the purge, a separate opt-in, deletes the bytes under a session the catalog vends for the row and then asks the catalog to
end it.

The deadline is data, stamped when the drop commits, so a grace period shortened later ends no window someone is still
inside. A name is free again the moment its object is dropped, so several trashed objects may have held one, each its own
row: :func:`named` finds them by the name a door is addressed by, and :func:`get` reads one by its uuid.

Every read carries the database's clock (:attr:`TrashRecord.read_at`), which a deadline is judged by wherever no caller
passes an instant: the catalog's replicas and maintenance then agree on which side of a deadline a drop is. This module
reads; every change to a row is the catalog's, at its own doors.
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

#: The character after ``$``, the separator of a canonical id's segments: a name under ``a`` sorts in ``[a$, a%)``.
_AFTER_SEPARATOR: Final = "%"


class TrashRecord(BaseModel):
    """What a drop kept of one table or namespace, as its row holds it."""

    model_config = ConfigDict(frozen=True)

    kind: TrashKind
    #: The canonical id the object was dropped under.
    id: str
    uuid: str
    #: Where a table has its bytes, with no trailing slash; empty for a namespace and a declared-only table.
    location: str = ""
    dropped_by: str = ANONYMOUS
    dropped_at: datetime
    #: Until when an undrop restores the object.
    deadline: datetime
    #: A namespace's properties: their only copy, since its ``__manifest`` row went with the drop. Among them is
    #: ``rask.requires_run``, which only an admin may set, so an undrop that lost them would let the namespace's owner
    #: shed the run rule.
    properties: dict[str, str] | None = None
    #: The uuid of the namespace the object was dropped from, which its announcements name it under when no live
    #: namespace holds that name any more.
    namespace_uuid: str | None = None
    #: The uuid of the namespace whose recoverable cascade dropped the object, that namespace's own row included: the
    #: namespace undrop restores exactly what one cascade dropped.
    cascade: str | None = None
    #: Bytes a destroying drop left to delete ([[LH-532]]): no undrop restores them.
    is_residue: bool = False
    #: The id of the drop that trashed the object.
    drop: str | None = None
    #: The step a request claimed the object for and has not confirmed, and that request: nothing else restores, releases
    #: or ends the object until it is confirmed or the catalog settles it.
    owed_step: OwedStep | None = None
    owed_by: str | None = None
    #: When the object's grants were revoked, past its deadline (ADR 0146).
    released_at: datetime | None = None
    #: How many times the purge declined the object, and why it last did.
    refusals: int = 0
    #: The database's clock when the row was read.
    read_at: datetime

    @property
    def is_released(self) -> bool:
        """Whether the object's grants were revoked past its deadline (ADR 0146)."""
        return self.released_at is not None

    @property
    def expires_at(self) -> str:
        """The deadline as text, for an answer that names it."""
        return self.deadline.isoformat()

    def past_deadline(self, *, now: datetime | None = None) -> bool:
        """Whether the grace period has ended, at ``now`` or else when the row was read: no undrop restores the object from
        then on (ADR 0146). The one rule a listing, the undrop's refusal and the release read."""
        return self.deadline <= (now or self.read_at)


def record(row: GovernedObjectRow, *, read_at: datetime) -> TrashRecord:
    """The trash ``row`` holds, read at ``read_at``.

    Raises:
        TypeError: ``row`` is of an object no drop trashed.
    """
    if row.dropped_at is None or row.deadline is None or row.dropped_as is None:
        raise TypeError(f"the governed object {row.object_uuid} is not in the trash")
    return TrashRecord(
        kind=row.kind,
        id=row.dropped_as,
        uuid=str(row.object_uuid),
        location=(row.location or "").rstrip("/"),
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
    """The trash of the object ``uuid`` names, or ``None`` when no drop keeps it (or it is not a ``kind``)."""
    of_kind = (col(GovernedObjectRow.kind) == kind,) if kind is not None else ()
    found = await _records(session, col(GovernedObjectRow.object_uuid) == uuids.UUID(uuid), *of_kind)
    return found[0] if found else None


async def keeps(session: AsyncSession, uuid: str) -> bool:
    """Whether a drop keeps the object ``uuid`` names."""
    kept = await session.exec(select(GovernedObjectRow.object_uuid).where(_trashed(), col(GovernedObjectRow.object_uuid) == uuids.UUID(uuid)))
    return kept.first() is not None


async def kept_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of ``object_uuids`` a drop keeps, read in one query however many there are."""
    return await _trashed_among(session, object_uuids)


async def awaiting_purge_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of ``object_uuids`` a destroying drop left for the purge, their bytes not yet deleted; one query."""
    return await _trashed_among(session, object_uuids, col(GovernedObjectRow.residue).is_(True))


async def _trashed_among(session: AsyncSession, object_uuids: Collection[str], *also: ColumnElement[bool]) -> set[str]:
    keys = {uuids.UUID(each): each for each in object_uuids}
    if not keys:
        return set()
    # One array, since a list bound one parameter per object stops at the 65,535 parameters a statement may carry.
    kept = await session.exec(
        select(GovernedObjectRow.object_uuid).where(_trashed(), *also, col(GovernedObjectRow.object_uuid) == any_(literal(list(keys), ARRAY(Uuid))))
    )
    return {keys[key] for key in kept.all()}


async def named(session: AsyncSession, canonical_id: str, *, kind: TrashKind) -> list[TrashRecord]:
    """Every trashed ``kind`` object that was dropped while ``canonical_id`` named it, in the order of their uuids."""
    return await _records(
        session, col(GovernedObjectRow.dropped_as) == canonical_id, col(GovernedObjectRow.kind) == kind, order=[col(GovernedObjectRow.object_uuid)]
    )


async def of_cascade(session: AsyncSession, cascade: str, *, drop: str) -> list[TrashRecord]:
    """Everything the recoverable cascade ``drop`` of the namespace ``cascade`` names dropped, that namespace included.

    By the drop as well as its root: a root that stands again keeps its uuid, so what an earlier cascade of it left in
    the trash (a part its undrop gave back, or one its withdrawn drop had detached) is not a later cascade's to restore.
    """
    return await _records(session, (col(GovernedObjectRow.cascade) == uuids.UUID(cascade)) & (col(GovernedObjectRow.drop_id) == drop))


async def under(session: AsyncSession, canonical_id: str) -> list[TrashRecord]:
    """Every trashed object dropped under the name ``canonical_id`` or beneath it, in the order a listing pages by: the
    name, then the uuid."""
    name = col(GovernedObjectRow.dropped_as)
    beneath = (name >= f"{canonical_id}$") & (name < f"{canonical_id}{_AFTER_SEPARATOR}")
    return await _records(session, (name == canonical_id) | beneath, order=[name, col(GovernedObjectRow.object_uuid)])


async def page_beneath(session: AsyncSession, canonical_id: str, *, after: tuple[str, uuids.UUID] | None, limit: int) -> list[TrashRecord]:
    """Up to ``limit`` trashed objects dropped under a name beneath ``canonical_id``, after the key ``after`` (the name,
    then the uuid): a keyset read in the listing's order (``governed_objects_trash_by_name``)."""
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
    # One a request's step is owed on is that request's, or the catalog's to settle, before anything is asked of it.
    return [
        col(GovernedObjectRow.released_at).is_(None),
        col(GovernedObjectRow.owed_step).is_(None),
        col(GovernedObjectRow.deadline) <= func.statement_timestamp(),
    ]


async def due_for_release(session: AsyncSession, *, limit: int, after: TrashRecord | None = None) -> list[TrashRecord]:
    """At most ``limit`` trashed objects past their deadline whose grants still stand and no step is owed on, the least
    refused first and then the longest due, so one the catalog keeps refusing starves no other; those sorting behind
    ``after`` where a caller pages."""
    behind = ()
    if after is not None:
        position = tuple_(col(GovernedObjectRow.refusals), col(GovernedObjectRow.deadline), col(GovernedObjectRow.object_uuid))
        behind = (position > tuple_(literal(after.refusals), literal(after.deadline), literal(uuids.UUID(after.uuid))),)
    return await _records(session, *_due_for_release(), *behind, order=_least_refused_first(), limit=limit)


async def count_due_for_release(session: AsyncSession) -> int:
    """How many trashed objects :func:`due_for_release` orders."""
    counted = await session.exec(select(func.count()).select_from(GovernedObjectRow).where(_trashed(), *_due_for_release()))
    return counted.one()


async def due_for_purge(session: AsyncSession, *, limit: int) -> list[TrashRecord]:
    """At most ``limit`` released objects, whose bytes the purge may delete, in the order of :func:`due_for_release`."""
    return await _records(session, col(GovernedObjectRow.released_at).is_not(None), order=_least_refused_first(), limit=limit)


async def count_due_for_purge(session: AsyncSession) -> int:
    """How many released objects :func:`due_for_purge` orders."""
    counted = await session.exec(select(func.count()).select_from(GovernedObjectRow).where(_trashed(), col(GovernedObjectRow.released_at).is_not(None)))
    return counted.one()
