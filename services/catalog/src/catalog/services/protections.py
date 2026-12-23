"""Deletion protection of a table or a namespace, kept on the object's row (`rask.governed_objects`).

A namespace with no row is not protected. Its row is written by the first change that needs one.
"""

import uuid
from collections.abc import Collection
from typing import Literal

from lance_namespace import ConcurrentModificationError, InvalidTableStateError, NamespaceNotEmptyError
from sqlalchemy import ColumnElement, Uuid, and_, any_, exists, func, literal, not_
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import LabelRow
from catalog.services.owed_control import CatalogControl
from catalog.services.registries import ProtectionChange
from catalog.services.request_lease import LEASE
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.problems.ns_errors import ProblemExtensions
from lakehouse.records.governed_objects import GovernedObjectRow


class ProtectedTableError(ProblemExtensions, InvalidTableStateError):
    """A table is protected against deletion. The problem body names it as `protected`.

    The class name becomes the problem's `type`, by which a client tells this from any other invalid state (code 19).
    """

    def __init__(self, message: str, *, protected: str) -> None:
        super().__init__(message)
        self.extensions = {"protected": protected}


class ProtectedContainerError(ProblemExtensions, NamespaceNotEmptyError):
    """A namespace, warehouse or project is protected against deletion.

    The problem body holds its id as `protected`: its name, or the uuid of a namespace whose name the catalog no longer
    knows. The class name becomes the problem's `type`, by which a client tells this from a container that still holds
    something (code 3 as well).
    """

    def __init__(self, message: str, *, protected: str) -> None:
        super().__init__(message)
        self.extensions = {"protected": protected}


def require_not_protected(*, protected: bool, kind: str, obj_id: str, force: bool) -> None:
    """Refuse to delete a protected object unless `force` is set.

    `force` overrides the protection and nothing else: the caller must have checked the authorization to delete already.

    Raises:
        ProtectedTableError: A table is protected (code 19). It must not be code 3, on which a client would empty the
            namespace and try again.
        ProtectedContainerError: A namespace, warehouse or project is protected (code 3).
    """
    if force or not protected:
        return
    refusal = ProtectedTableError if kind == "table" else ProtectedContainerError
    raise refusal(
        f"{kind} '{obj_id}' is protected against deletion. Pass force=true to override "
        f"(protection only — the same authorization is still required), or clear the flag first.",
        protected=obj_id,
    )


def fence_stands() -> ColumnElement[bool]:
    """Whether a drop holds the fence of a namespace's row (`catalog.services.namespace_fences`)."""
    return and_(col(GovernedObjectRow.cascade_fence).is_not(None), col(GovernedObjectRow.cascade_fenced_at) > func.now() - LEASE)


def _among(keys: Collection[uuid.UUID]) -> ColumnElement[bool]:
    """Match the rows of `keys`, as one array parameter. A large cascade passes the 65,535 parameters of one statement."""
    return col(GovernedObjectRow.object_uuid) == any_(literal(list(keys), ARRAY(Uuid)))


async def armer(database: Database, object_uuid: str) -> str | None:
    """The OpenFGA user who last protected the object, or `None` where it is not protected."""
    async with database.reading() as session:
        armed = await session.exec(
            select(GovernedObjectRow.protected_by).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid), col(GovernedObjectRow.protected))
        )
        by = armed.first()
    return None if by is None else str(by)


async def armed_among(session: AsyncSession, object_uuids: Collection[str]) -> set[str]:
    """Those of `object_uuids` that are protected."""
    keys = {uuid.UUID(each): each for each in object_uuids}
    if not keys:
        return set()
    armed = await session.exec(select(GovernedObjectRow.object_uuid).where(_among(keys), col(GovernedObjectRow.protected)))
    return {keys[key] for key in armed.all()}


async def change_announced(
    database: Database, control: CatalogControl, object_uuid: str, *, event: CatalogControlEvent, kind: Literal["table", "namespace"], change: ProtectionChange
) -> None:
    """Set or clear an object's protection and announce it. The change and its event commit together.

    A call that changes nothing is not announced. Protection another user already set is a change: the row then names the
    caller.

    Raises:
        ConcurrentModificationError: The object was dropped or deregistered, or is being. Nothing changed.
    """
    async with database.writing() as session:
        if change.protected:
            changed = await arm(session, object_uuid, kind=kind, by=change.by)
            if changed is None:
                raise ConcurrentModificationError(
                    f"cannot protect {event.object_name}: it was removed, or is being removed, by another request; describe it and retry"
                )
        else:
            changed = await clear(session, [object_uuid])
        owed = await control.owe(session, event) if changed else None
    await control.send(owed)


async def arm(session: AsyncSession, object_uuid: str, *, kind: Literal["table", "namespace"], by: str) -> bool | None:
    """Protect the object, and say whether `by` was not already the one who had.

    `None` where it is in the trash, is being dropped or deregistered, or has no row. The row is held from the read on,
    because a removal writes the same row on condition that it is not protected: one of the two then waits for the other.
    """
    key = col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid)
    standing = select(GovernedObjectRow.protected, GovernedObjectRow.protected_by).where(
        key,
        col(GovernedObjectRow.kind) == kind,
        col(GovernedObjectRow.dropped_at).is_(None),
        col(GovernedObjectRow.owed_step).is_distinct_from("deregister"),
        not_(fence_stands()),
    )
    row = (await session.exec(standing.with_for_update(key_share=True))).first()
    if row is None:
        return None
    if row == (True, by):
        return False
    await session.exec(update(GovernedObjectRow).where(key).values(protected=True, protected_by=by))
    return True


async def clear(session: AsyncSession, object_uuids: Collection[str]) -> bool:
    """Clear the protection of each object, and say whether any had it. One that has none is left as it is."""
    if not object_uuids:
        return False
    armed = update(GovernedObjectRow).where(_among([uuid.UUID(each) for each in object_uuids]), col(GovernedObjectRow.protected))
    cleared = await session.exec(armed.values(protected=False, protected_by=None).returning(col(GovernedObjectRow.object_uuid)))
    return cleared.first() is not None


async def write_namespace_row(session: AsyncSession, namespace_uuid: str) -> bool:
    """Give the namespace a row where it has none, and say whether one was written.

    A change that must not outlive the namespace then locks the row (`lakehouse.records.governed_objects.hold_standing`).
    """
    written = insert(GovernedObjectRow).values(object_uuid=uuid.UUID(namespace_uuid), kind="namespace").on_conflict_do_nothing()
    return (await session.exec(written.returning(col(GovernedObjectRow.object_uuid)))).first() is not None


async def forget_bare_namespace_row(session: AsyncSession, namespace_uuid: str) -> None:
    """Delete the row `write_namespace_row` wrote for a namespace that turned out to be gone, unless the row is in use."""
    bare = (
        col(GovernedObjectRow.kind) == "namespace",
        col(GovernedObjectRow.protected).is_(False),
        col(GovernedObjectRow.dropped_at).is_(None),
        col(GovernedObjectRow.owed_step).is_(None),
        col(GovernedObjectRow.cascade_fence).is_(None),
        ~exists().where(col(LabelRow.object_uuid) == col(GovernedObjectRow.object_uuid)),
    )
    await session.exec(delete(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(namespace_uuid), *bare))


async def forget(session: AsyncSession, object_uuid: str, *, kind: str) -> bool:
    """Delete the row of an object that has ended, and say whether there was one.

    The kind must match: a grant can name a namespace's uuid as a table, and ending that table must not delete the
    namespace's row.
    """
    row = delete(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == uuid.UUID(object_uuid), col(GovernedObjectRow.kind) == kind)
    return (await session.exec(row.returning(col(GovernedObjectRow.object_uuid)))).first() is not None
