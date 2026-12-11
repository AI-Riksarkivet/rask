"""The fence a cascade raises on the namespace it drops before it lists what the namespace holds ([[LH-634]]).

A cascade removes what it listed, so an object recorded under the namespace after the listing would stand on in a
namespace the cascade marked dropped. The fence closes that: the cascade commits it on the namespace's row before the
listing, and a create reads it once its object is recorded, undoing and refusing a create under a fenced namespace, or
under one a recoverable cascade has marked dropped and not yet detached. Each create is therefore either recorded before
the fence committed, and so listed, or refused. A fence names the request that raised it and holds for a request's
lease from its last renewal: a destroying cascade renews it as it removes each table, a step the request lease bounds
too, so a fence holds while its cascade works and one a stopped request left is passed over once the lease has run,
and the next cascade raises its own. A recoverable cascade marks the namespace dropped before its first table goes,
which fences it without a lease.
"""

import uuid
from collections.abc import Collection
from typing import Final

from lance_namespace import ConcurrentModificationError
from sqlalchemy import ColumnElement, Uuid, and_, any_, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.request_lease import LEASE
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = ["lower", "raise_fence", "renew", "require_unfenced"]

Row: Final = GovernedObjectRow


def _holding() -> ColumnElement[bool]:
    return and_(col(Row.cascade_fence).is_not(None), col(Row.cascade_fenced_at) > func.now() - LEASE)


async def raise_fence(database: Database, namespace_uuid: str, *, segments: list[str], by: str) -> None:
    """Fence the namespace ``namespace_uuid`` for the cascade of the request ``by``, committed before it returns.

    Raises:
        ConcurrentModificationError: Another request's cascade holds the namespace's fence, or a drop has marked it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    statement = insert(Row).values(object_uuid=uuid.UUID(namespace_uuid), kind="namespace", cascade_fence=by, cascade_fenced_at=func.now())
    free = and_(col(Row.dropped_at).is_(None), or_(col(Row.cascade_fence).is_(None), col(Row.cascade_fenced_at) <= func.now() - LEASE))
    raised = statement.on_conflict_do_update(index_elements=["object_uuid"], set_={"cascade_fence": by, "cascade_fenced_at": func.now()}, where=free).returning(
        col(Row.object_uuid)
    )
    async with database.writing() as session:
        done = (await session.exec(raised)).first()
    if done is None:
        raise ConcurrentModificationError(f"namespace {fga_ids.canonical_object_id(segments)} is being dropped by another request; retry")


async def renew(database: Database, *, by: str, segments: list[str]) -> None:
    """Renew the fence the request ``by`` raised for another lease, as its cascade takes its next step: its own fence,
    however long ago it was stamped, while no other cascade has raised one in its place.

    Raises:
        ConcurrentModificationError: Another cascade raised its own fence once this one's lease ran; the cascade stops, a
            smaller subtree left for a retry to finish.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    renewing = update(Row).where(col(Row.cascade_fence) == by).values(cascade_fenced_at=func.now()).returning(col(Row.object_uuid))
    async with database.writing() as session:
        renewed = (await session.exec(renewing)).first()
    if renewed is None:
        raise ConcurrentModificationError(f"the cascade dropping namespace {fga_ids.canonical_object_id(segments)} lost its fence to another; retry")


async def lower(database: Database, *, by: str) -> None:
    """Lower the fence the request ``by`` raised, wherever it still stands.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.writing() as session:
        await session.exec(update(Row).where(col(Row.cascade_fence) == by).values(cascade_fence=None, cascade_fenced_at=None))


async def _fenced_among(session: AsyncSession, namespace_uuids: Collection[str]) -> bool:
    among = col(Row.object_uuid) == any_(literal([uuid.UUID(each) for each in namespace_uuids], ARRAY(Uuid)))
    found = await session.exec(select(Row.object_uuid).where(among, or_(col(Row.dropped_at).is_not(None), _holding())).limit(1))
    return found.first() is not None


async def require_unfenced(database: Database, namespace_uuids: Collection[str], *, resource: str, segments: list[str]) -> None:
    """Refuse the ``resource`` recorded at ``segments`` where any of ``namespace_uuids``, the namespaces above it, is
    fenced by a cascade or marked dropped by one: the cascade may have listed them already, so the object would stand
    on in a namespace the cascade drops. The caller undoes what it recorded.

    Raises:
        ConcurrentModificationError: A namespace above it is being dropped.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if not namespace_uuids:
        return
    async with database.reading() as session:
        fenced = await _fenced_among(session, namespace_uuids)
    if fenced:
        raise ConcurrentModificationError(
            f"a namespace above {resource} {fga_ids.canonical_object_id(segments)} is being dropped by a cascade; the {resource} was not created"
        )
