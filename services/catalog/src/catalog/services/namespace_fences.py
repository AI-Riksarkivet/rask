"""The fence that keeps new objects out of a namespace while a request drops it.

Lance checks that a namespace is empty and deletes it in two steps, so an object recorded in between would be left in no
namespace. A drop therefore commits the fence before it looks at what the namespace holds, and a create looks for a fence
after it has recorded its object, and undoes the object if there is one. In that order every new object is either seen by
the drop or refused.

A drop into the trash looks for a fence too, since an object cannot be restored into a namespace that is gone. It looks in
the transaction that marks the object, and a fence waits for that transaction (`keep_out_drops`).

The fence is raised only on a namespace that is not protected, and no namespace is protected while its fence stands, so
the row also decides between a drop and a protection. A fence that is not renewed within the request lease no longer
holds, so a drop whose request died blocks nobody for longer.
"""

import uuid
from collections.abc import Collection
from typing import Final

from lance_namespace import ConcurrentModificationError
from sqlalchemy import ColumnElement, Uuid, and_, any_, false, func, literal, not_, or_, true
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import delete_runs, protections, row_locks
from lakehouse.database import Database
from lakehouse.governed import fga_ids
from lakehouse.records.governed_objects import GovernedObjectRow
from lakehouse.records.warehouse_records import WarehouseRow


__all__ = ["keep_out_drops", "lower", "raise_fence", "renew", "require_no_drop"]

Row: Final = GovernedObjectRow


def _drop_key(namespace_uuid: str) -> str:
    return f"rask.namespace-drop:{namespace_uuid}"


async def raise_fence(database: Database, namespace_uuid: str, *, segments: list[str], by: str, force: bool) -> None:
    """Fence the namespace `namespace_uuid` for the request `by`. The fence is committed when this returns.

    Args:
        database: The catalog's database.
        namespace_uuid: The namespace to be dropped. It is given a row if it has none.
        segments: Its name, for the error.
        by: The id the request lowers the fence with.
        force: Whether to fence the namespace even if it is protected.

    Raises:
        ProtectedContainerError: The namespace is protected and `force` is not set.
        ConcurrentModificationError: Another request holds the namespace's fence, or a drop has marked it.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    statement = insert(Row).values(object_uuid=uuid.UUID(namespace_uuid), kind="namespace", cascade_fence=by, cascade_fenced_at=func.now())
    free = and_(col(Row.dropped_at).is_(None), not_(protections.fence_stands()), true() if force else col(Row.protected).is_(False))
    raised = statement.on_conflict_do_update(index_elements=["object_uuid"], set_={"cascade_fence": by, "cascade_fenced_at": func.now()}, where=free).returning(
        col(Row.object_uuid)
    )
    async with database.writing() as session:
        # Waits for every drop that is moving something out of this namespace into the trash.
        await row_locks.hold_key(session, _drop_key(namespace_uuid))
        if (await session.exec(raised)).first() is not None:
            return
        protected = (await session.exec(select(Row.protected).where(col(Row.object_uuid) == uuid.UUID(namespace_uuid)))).first()
    canonical = fga_ids.canonical_object_id(segments)
    protections.require_not_protected(protected=bool(protected), kind="namespace", obj_id=canonical, force=force)
    raise ConcurrentModificationError(f"namespace {canonical} is being dropped by another request; retry")


def _raised_by(namespace_uuid: str, by: str) -> ColumnElement[bool]:
    # The row's key is needed because no index holds the fence, and a cascade renews it once per table.
    return and_(col(Row.object_uuid) == uuid.UUID(namespace_uuid), col(Row.cascade_fence) == by)


async def renew(database: Database, namespace_uuid: str, *, by: str, segments: list[str]) -> None:
    """Renew the fence the request `by` raised on a namespace, even past its lease if no other drop has replaced it.

    Raises:
        ConcurrentModificationError: Another drop raised its own fence. This one must stop; a retry finishes what is left.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    renewing = update(Row).where(_raised_by(namespace_uuid, by)).values(cascade_fenced_at=func.now()).returning(col(Row.object_uuid))
    async with database.writing() as session:
        renewed = (await session.exec(renewing)).first()
    if renewed is None:
        raise ConcurrentModificationError(f"the cascade dropping namespace {fga_ids.canonical_object_id(segments)} lost its fence to another; retry")


async def lower(database: Database, namespace_uuid: str, *, by: str) -> None:
    """Lower the fence the request `by` raised on a namespace, if it still stands, and delete a row that held nothing else.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.writing() as session:
        # Locked by a statement of its own, so that the delete below sees a label attached while this waited for the row.
        held = select(Row.object_uuid).where(_raised_by(namespace_uuid, by)).with_for_update()
        if (await session.exec(held)).first() is None:
            return
        await session.exec(update(Row).where(_raised_by(namespace_uuid, by)).values(cascade_fence=None, cascade_fenced_at=None))
        await protections.forget_bare_namespace_row(session, namespace_uuid)


async def keep_out_drops(session: AsyncSession, namespace_uuids: Collection[str], *, resource: str, segments: list[str]) -> None:
    """Refuse to move an object to the trash while a namespace above it is being dropped, and keep such a drop from starting.

    A drop that raises its fence on one of `namespace_uuids` waits until `session`'s transaction ends, and then finds the
    object in the trash.

    Call it before `session` locks any row. A drop holds its key while it waits for its namespace's row, so a transaction
    that held that row while it waited for the key would deadlock with it.

    Raises:
        ConcurrentModificationError: A namespace above the object is being dropped, or was dropped.
    """
    if not namespace_uuids:
        return
    await row_locks.share_keys(session, [_drop_key(each) for each in namespace_uuids])
    # A statement of its own, so that it sees a fence committed while the one above waited.
    if (await session.exec(select(_any_goes(namespace_uuids)))).one():
        raise _dropped_above(f"{resource} {fga_ids.canonical_object_id(segments)}")


def _any_goes(namespace_uuids: Collection[str]) -> ColumnElement[bool]:
    among = col(Row.object_uuid) == any_(literal([uuid.UUID(each) for each in namespace_uuids], ARRAY(Uuid)))
    return select(Row.object_uuid).where(among, or_(col(Row.dropped_at).is_not(None), protections.fence_stands())).exists()


def _dropped_above(named: str) -> ConcurrentModificationError:
    return ConcurrentModificationError(f"a namespace above {named} is being dropped by another request; retry once that is over")


async def require_no_drop(
    database: Database, namespace_uuids: Collection[str], *, warehouse: str | None, resource: str, segments: list[str], left_owed: bool = False
) -> None:
    """Refuse a new object when something above it is being dropped. The caller undoes what it recorded.

    Args:
        database: The catalog's database.
        namespace_uuids: The namespaces above the object.
        warehouse: The registered warehouse the object is in, or `None` for the estate's, which has no row and no delete.
        resource: What the object is, for the error.
        segments: The object's name, for the error.
        left_owed: Whether the object is one a stopped request left for the catalog to settle. Its warehouse then refuses it
            only while an attempt runs the delete. A delete that failed half way keeps its mark, and it may not succeed
            before the object is settled.

    Raises:
        ConcurrentModificationError: A namespace above it is being dropped, or its warehouse is being deleted.
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        namespace_goes, warehouse_goes = (await session.exec(select(_any_goes(namespace_uuids), _warehouse_goes(warehouse, left_owed=left_owed)))).one()
    named = f"{resource} {fga_ids.canonical_object_id(segments)}"
    if warehouse_goes:
        raise ConcurrentModificationError(f"warehouse {warehouse} is being deleted, so nothing new can be added to it ({named})")
    if namespace_goes:
        raise _dropped_above(named)


def _warehouse_goes(warehouse: str | None, *, left_owed: bool) -> ColumnElement[bool]:
    if warehouse is None:
        return false()
    row = select(WarehouseRow.id).where(col(WarehouseRow.id) == warehouse)
    if left_owed:
        attempt, since = col(WarehouseRow.deleting_attempt), col(WarehouseRow.deleting_since)
        return row.where(attempt.is_not(None), not_(delete_runs.free_for_another(attempt, since))).exists()
    return not_(row.where(col(WarehouseRow.deleted_at).is_(None), col(WarehouseRow.deleting_by).is_(None)).exists())
