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

from sqlalchemy import ColumnElement, Uuid, any_, literal
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import GovernedObjectRow
from catalog.services.owed_control import CatalogControl
from catalog.services.registries import ProtectionChange
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent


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
    0230 §7), and is sent once that transaction has committed."""
    async with database.writing() as session:
        if change.protected:
            await arm(session, object_uuid, kind=kind, by=change.by)
        else:
            await clear(session, [object_uuid])
        owed = await control.owe(session, event)
    await control.send(owed)


async def arm(session: AsyncSession, object_uuid: str, *, kind: Literal["table", "namespace"], by: str) -> None:
    """Arm the protection of the ``kind`` object ``object_uuid`` names, naming ``by`` as who armed it."""
    armed = insert(GovernedObjectRow).values(object_uuid=uuid.UUID(object_uuid), kind=kind, protected=True, protected_by=by)
    await session.exec(armed.on_conflict_do_update(index_elements=["object_uuid"], set_={"protected": True, "protected_by": armed.excluded.protected_by}))


async def clear(session: AsyncSession, object_uuids: Collection[str]) -> None:
    """Clear the protection of each object ``object_uuids`` names; one with no row has none to clear."""
    if not object_uuids:
        return
    armed = update(GovernedObjectRow).where(_among([uuid.UUID(each) for each in object_uuids]), col(GovernedObjectRow.protected))
    await session.exec(armed.values(protected=False, protected_by=None))


async def forget(session: AsyncSession, object_uuid: str) -> None:
    """Delete the row of the object ``object_uuid`` names, at that object's ending."""
    await session.exec(delete(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid)))
