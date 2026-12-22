"""How long a drop can be undone, and which dropped object an undrop restores.

A name is free as soon as its object is dropped, so several dropped objects may have held one name, each with its own uuid
and grants. An undrop restores exactly one of them.
"""

import uuid

from lance_namespace import InvalidTableStateError
from pydantic import BaseModel, ConfigDict

from catalog.core.config import Settings
from catalog.schemas import TrashEntry
from catalog.services import warehouses
from lakehouse.database import Database
from lakehouse.records.trash import TrashRecord


def entry(record: TrashRecord) -> TrashEntry:
    """`record` as a trash door answers it.

    `expired` comes from the check the undrop refuses by, so a listing never shows as recoverable what the undrop refuses.
    """
    return TrashEntry(
        kind=record.kind,
        id=record.id,
        uuid=record.uuid,
        location=record.location,
        dropped_by=record.dropped_by,
        dropped_at=record.dropped_at,
        expires_at=record.deadline,
        expired=record.past_deadline(),
    )


class ListingKey(BaseModel):
    """The dropped object a page of a trash listing resumes after."""

    model_config = ConfigDict(frozen=True)

    name: str
    uuid: uuid.UUID

    @classmethod
    def of(cls, record: TrashRecord) -> ListingKey:
        """The key of `record`."""
        return cls(name=record.id, uuid=uuid.UUID(record.uuid))


async def drop_grace_days(database: Database, settings: Settings, segments: list[str]) -> float:
    """The days a drop of the object `segments` names stays recoverable; 0 means the drop destroys it.

    It is the warehouse's delete profile, else the estate's grace period. The trash record keeps the deadline, so a later
    change of the profile does not move it.
    """
    async with database.reading() as session:
        return await warehouses.grace_days_under(session, segments, estate=settings.trash_grace_days)


def the_one_named(records: list[TrashRecord], *, kind: str, name: str, act: str) -> TrashRecord:
    """The only record among `records`, all dropped under `name`. `act` is the request's verb, for the error's text.

    Raises:
        InvalidTableStateError: Several dropped objects held the name. The message lists each uuid and deadline.
    """
    if len(records) == 1:
        return records[0]
    listed = "; ".join(f"{record.uuid} (dropped {record.dropped_at.isoformat()}, recoverable until {record.expires_at})" for record in records)
    raise InvalidTableStateError(f"{len(records)} dropped {kind}s held the name {name!r}: {listed}. Name the one to {act} with ?uuid=<uuid>.")


def require_its_own_parent(record: TrashRecord, *, standing: str | None, name: str) -> None:
    """Refuse to restore `record` into another namespace than the one it was dropped from.

    That namespace may have been dropped too, and another created under its name with an owner of its own. Restoring into it
    would put the object in a namespace whose owner never let the caller create there.

    Raises:
        InvalidTableStateError: `standing`, the uuid of the namespace at the parent's name, is not the one it was dropped from.
    """
    dropped_from = record.namespace_uuid
    if dropped_from is not None and standing is not None and standing != dropped_from:
        raise InvalidTableStateError(f"cannot undrop {name!r}: the namespace it was dropped from is gone, and another namespace holds its name now")


def require_restorable(record: TrashRecord, *, name: str) -> None:
    """Refuse to restore a record whose drop is final.

    A residue record names bytes that a destructive drop left for the purge, and some may be gone already. Past its deadline a
    drop is final even while the bytes still stand (ADR 0146).

    Raises:
        InvalidTableStateError: `record` is a residue record, or its grace period has ended.
    """
    if record.is_residue:
        raise InvalidTableStateError(f"cannot undrop {name!r}: a destructive drop left its bytes for the purge to delete, not for an undrop")
    if record.past_deadline() or record.is_released:
        raise InvalidTableStateError(
            f"cannot undrop {name!r}: its grace period ended at {record.expires_at}, so the drop is final and the trash purge reclaims its bytes"
        )
