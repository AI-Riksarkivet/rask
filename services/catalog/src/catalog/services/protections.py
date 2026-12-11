"""A table's or a namespace's deletion protection, as its row in the catalog's database holds it (``rask.governed_objects``,
ADR 0230 §1).

Its owner arms it, and every door that would destroy the object then refuses unless its caller passes ``force=true``
(`catalog.api.authz.hierarchy`). The row is keyed by the uuid the catalog minted for its object (ADR 0173 §8), so a
rename keeps the protection and the object's ending deletes the row. Nothing is migrated into the table: an object with
no row is one nobody protected (ADR 0230 §13), and its row is written the first time its protection is armed. Each arm
names its caller as the armer, whom the protection's read answers so a refused drop's caller knows whom to ask; a
warehouse's and a project's row keeps its first armer instead, since git's declaration arms them again on every converge
(`catalog.services.registries`).
"""

import uuid
from collections.abc import Collection
from typing import Literal

from lance_namespace import ConcurrentModificationError, InvalidTableStateError, NamespaceNotEmptyError
from sqlalchemy import ColumnElement, Uuid, any_, literal
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.owed_control import CatalogControl
from catalog.services.registries import ProtectionChange
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.records.governed_objects import GovernedObjectRow


class ProtectedTableError(InvalidTableStateError):
    """A table that is protected against deletion.

    The spec's code for it is the invalid state's (19). A class of its own gives the refusal a problem ``type`` of its
    own (the envelope titles a problem by its error's class), so a client tells "protected" from every other invalid
    state by a member it can dispatch on, where the sentence is for a person.
    """


class ProtectedContainerError(NamespaceNotEmptyError):
    """A namespace, warehouse or project that is protected against deletion.

    The spec's code for it is the not-empty container's (3), which the same doors also answer for a container that
    still holds something. The remedies differ (clear the flag or force, against emptying it), so this refusal has a
    problem ``type`` of its own to tell the two apart by.
    """


def require_not_protected(protected: bool, *, kind: str, obj_id: str, force: bool) -> None:
    """Refuse to delete an object marked ``protected`` unless the caller passed ``force=true``.

    Deletion protection: an opt-in flag on the object's own row in the catalog's database that makes the object
    refuse deletion. It is what makes ``cascade`` survivable — a
    fat-fingered cascade cannot take a protected object with it — and it is the ONE thing standing
    between a mistyped id and an irreversible purge.

    ``force`` overrides the PROTECTION ONLY. It is not an authz bypass: the FGA gate has already run
    (and runs identically with or without it), so a caller who may not delete this object cannot
    delete it by forcing. Two independent locks, and force turns exactly one.

    THE REFUSAL IS SHAPED LIKE THE OBJECT IT REFUSES, because a client acts on the code and not on the
    sentence. A protected TABLE raises ``InvalidTableStateError`` — `lance_docs/ns_catalog/spec.yaml:2431`
    defines code 19 as "Table is in an invalid state for the operation", which is exactly what protected
    is. Everything else raises ``NamespaceNotEmptyError`` (code 3), the spec's container-shaped "this
    will not be deleted right now".

    A TABLE NEVER ANSWERS CODE 3, and the reason is a client's retry rather than taste:
    ``NamespaceNotEmpty`` tells a generated client the container has contents, so the correct response
    to it is to empty the container and retry — against a table that was never full, and whose refusal
    no amount of emptying changes. The cascade path (:func:`require_descendants_unprotected`)
    makes it worse, because there the namespace genuinely IS non-empty: the client's retry is
    well-founded, it drops every unprotected sibling, and it still cannot pass the one protected table.

    ``warehouse`` and ``project`` keep code 3 by SCOPE, not by oversight: they are rask's own hierarchy
    and appear nowhere in the lance-ns spec, so every code is an approximation there and the
    container-shaped one is the closest. The table is the rung the spec covers and the rung clients are
    generated against, so it is the one where a wrong code has a reader.
    """
    if force or not protected:
        return
    refusal = ProtectedTableError if kind == "table" else ProtectedContainerError
    raise refusal(
        f"{kind} '{obj_id}' is protected against deletion. Pass force=true to override "
        f"(protection only — the same authorization is still required), or clear the flag first."
    )


def _among(keys: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """The rows of the objects ``keys`` names, bound as one array: a list bound one parameter per object stops at the
    65,535 parameters one statement may carry, which a cascade over a large enough subtree reaches."""
    return col(GovernedObjectRow.object_uuid) == any_(literal(list(keys), ARRAY(Uuid)))


async def armer(database: Database, object_uuid: str) -> str | None:
    """Who armed the protection of the object ``object_uuid`` names, the OpenFGA user they are, or ``None`` when it is
    not protected."""
    async with database.reading() as session:
        armed = await session.exec(
            select(GovernedObjectRow.protected_by).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid), col(GovernedObjectRow.protected))
        )
        return armed.first()


async def armed_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Which of ``object_uuids`` name a protected object, read in one query however many there are."""
    keys = {uuid.UUID(each): each for each in object_uuids}
    if not keys:
        return set()
    armed = await session.exec(select(GovernedObjectRow.object_uuid).where(_among(keys), col(GovernedObjectRow.protected)))
    return {keys[key] for key in armed.all()}


async def change_announced(
    database: Database, control: CatalogControl, object_uuid: str, *, event: CatalogControlEvent, kind: Literal["table", "namespace"], change: ProtectionChange
) -> None:
    """Arm or clear the protection of the ``kind`` object ``object_uuid`` names, as ``change`` asks, and announce it with
    ``event``: the event is owed in the transaction that changes the row, so the two commit together or not at all (ADR
    0230 §7), and is sent once that transaction has committed.

    Raises:
        ConcurrentModificationError: A drop marked the object since the door resolved its name; nothing changed.
    """
    async with database.writing() as session:
        if change.protected:
            if not await arm(session, object_uuid, kind=kind, by=change.by):
                raise ConcurrentModificationError(
                    f"cannot protect {event.object_name}: it was dropped while this request was being served; describe it and retry"
                )
        else:
            await clear(session, [object_uuid])
        owed = await control.owe(session, event)
    await control.send(owed)


async def arm(session: AsyncSession, object_uuid: str, *, kind: Literal["table", "namespace"], by: str) -> bool:
    """Arm the protection of the ``kind`` object ``object_uuid`` names, naming ``by`` as who armed it; ``False`` where a
    drop has marked the object, which is then in the trash and takes no protection, or where no table's row stands.

    One statement, whose condition is the arming's whole judgement: a drop's mark is one statement on the same row, so of
    an arming and a drop racing, the one the database takes first decides the other. A table's row stands from the door
    that made it, so its arming is an update; a namespace's row is written by the first change that needs one."""
    key = uuid.UUID(object_uuid)
    standing = col(GovernedObjectRow.dropped_at).is_(None)
    if kind == "table":
        armed_row = update(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == key, col(GovernedObjectRow.kind) == "table", standing)
        done = await session.exec(armed_row.values(protected=True, protected_by=by).returning(col(GovernedObjectRow.object_uuid)))
        return done.scalars().first() is not None
    armed = insert(GovernedObjectRow).values(object_uuid=key, kind=kind, protected=True, protected_by=by)
    done = await session.exec(
        armed.on_conflict_do_update(
            index_elements=["object_uuid"], set_={"protected": True, "protected_by": armed.excluded.protected_by}, where=standing
        ).returning(col(GovernedObjectRow.object_uuid))
    )
    return done.scalars().first() is not None


async def clear(session: AsyncSession, object_uuids: Collection[str]) -> None:
    """Clear the protection of each object ``object_uuids`` names; one with no row has none to clear."""
    if not object_uuids:
        return
    armed = update(GovernedObjectRow).where(_among([uuid.UUID(each) for each in object_uuids]), col(GovernedObjectRow.protected))
    await session.exec(armed.values(protected=False, protected_by=None))


async def forget(session: AsyncSession, object_uuid: str, *, kind: str) -> None:
    """Delete the row of the ``kind`` object ``object_uuid`` names, at that object's ending. Bound to the kind, so an
    ending handed the uuid of an object of another kind (a tuple written on ``table:<a namespace's uuid>``) deletes
    nothing of that object."""
    await session.exec(delete(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid), col(GovernedObjectRow.kind) == kind))
