"""What the trash doors share: how long a drop stays recoverable, which trashed object an undrop restores, and which
record no undrop restores. Where it re-attaches a table is ``table_objects.relative_location``, the rule every
re-registration shares.

A trash door stays addressed by name (ADR 0173 §9, [[LH-525]]). A name is free again the moment its object is
dropped, so several trashed objects may have held one, each its own uuid with its own grants and records: an undrop
restores exactly the one its caller names, and asks which when the name leads to several.
"""

import uuid

from lance_namespace import InvalidInputError, InvalidTableStateError

from catalog.core.config import Settings
from catalog.schemas import TrashEntry
from catalog.services import warehouses
from lakehouse.database import Database
from lakehouse.records.trash import TrashRecord


def entry(record: TrashRecord) -> TrashEntry:
    """What a trash door answers about ``record``: the object, the name it held, its deadline and which side of it.

    ``expired`` reads the deadline by :meth:`lakehouse.records.trash.TrashRecord.past_deadline`, the rule the undrop refuses by and maintenance releases
    the grants by (ADR 0146), so a listing never calls a drop recoverable that the undrop refuses.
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


def listing_key(record: TrashRecord) -> str:
    """Where ``record`` sorts in a trash listing, and the page token that resumes after it: its name, then its uuid.

    A name can lead to several trashed objects, so the name alone is no cursor; the uuid makes each key one object's. No
    name holds a control character or an edge space (``identifiers.require_names``), so the space parts the two.
    """
    return f"{record.id} {record.uuid}"


def listing_after(token: str) -> tuple[str, uuid.UUID]:
    """The name and uuid the page token ``token`` resumes a trash listing after (:func:`listing_key`).

    Raises:
        InvalidInputError: ``token`` is no key a trash listing gave.
    """
    name, _, key = token.rpartition(" ")
    if "\x00" in name:
        # No stored name holds a NUL, and Postgres text cannot carry one: the token was not this listing's.
        raise InvalidInputError("page_token is no token this listing gave")
    try:
        return name, uuid.UUID(key)
    except ValueError as exc:
        raise InvalidInputError(f"page_token {token!r} is no token this listing gave") from exc


async def drop_grace_days(database: Database, settings: Settings, segments: list[str]) -> float:
    """The days a recoverable drop of the object ``segments`` names stays recoverable, 0 for a destroying drop.

    Its warehouse's delete profile, else the estate's grace period (ADR 0146), read at the drop: the trash record stamps
    the deadline, so a profile changed later shortens no window already open.
    """
    async with database.reading() as session:
        return await warehouses.grace_days_under(session, segments, estate=settings.trash_grace_days)


def the_one_to_restore(records: list[TrashRecord], *, kind: str, name: str) -> TrashRecord:
    """The one trash record among ``records`` an undrop of ``name`` restores.

    Raises:
        InvalidTableStateError: Several trashed objects held the name; the answer lists each one's uuid and deadline,
            and ``?uuid=`` names one.
    """
    if len(records) == 1:
        return records[0]
    listed = "; ".join(f"{record.uuid} (dropped {record.dropped_at.isoformat()}, recoverable until {record.expires_at})" for record in records)
    raise InvalidTableStateError(f"{len(records)} dropped {kind}s held the name {name!r}: {listed}. Name the one to undrop with ?uuid=<uuid>.")


def require_its_own_parent(record: TrashRecord, *, standing: str | None, name: str) -> None:
    """Refuse restoring ``record`` into a namespace other than the one it was dropped from.

    A record keeps its namespace's uuid at the drop. Once that namespace is dropped too, its name is free, and another
    namespace created there is another uuid with its own owner: restoring into it would attach the trashed object
    under a namespace its caller was never granted a create on, while its grants still name its own.

    Raises:
        InvalidTableStateError: The live namespace at the parent's name is not the one the object was dropped from.
    """
    dropped_from = record.namespace_uuid
    if dropped_from is not None and standing is not None and standing != dropped_from:
        raise InvalidTableStateError(f"cannot undrop {name!r}: the namespace it was dropped from is gone, and another namespace holds its name now")


def require_restorable(record: TrashRecord, *, name: str) -> None:
    """Refuse restoring a record whose drop is final: a residue record, or one past its deadline.

    A residue record names bytes a destructive drop left for the purge to delete: its table was destroyed, not trashed,
    its row is gone and some of its objects may be too, so nothing an undrop re-attaches there is the table that was
    dropped ([[LH-532]]). Past ``expires_at`` the drop is DropTable's, its data deleted asynchronously by the purge, so
    no undrop restores it even while its bytes stand (ADR 0146).

    Raises:
        InvalidTableStateError: ``record`` is a residue record, or its grace period has ended.
    """
    if record.is_residue:
        raise InvalidTableStateError(f"cannot undrop {name!r}: a destructive drop left its bytes for the purge to delete, not for an undrop")
    if record.past_deadline() or record.is_released:
        raise InvalidTableStateError(
            f"cannot undrop {name!r}: its grace period ended at {record.expires_at}, so the drop is final and the trash purge reclaims its bytes"
        )
