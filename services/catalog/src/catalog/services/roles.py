"""A project's roles, rows of ``rask.roles`` in the catalog's database ([[LH-557]], ADR 0230).

A role exists while its row stands: the role doors write the role's ``project`` edge in OpenFGA and its row
(`catalog.api.v1.endpoints.roles`). The row holds the role's uuid, its OpenFGA object (``role:<uuid>``), so a role made
again under a name an ended role held is another object and inherits nothing. A name is unique in its project by the
table's constraint, so of two creates of one name the database admits one and the other is told the name is taken; an
ending deletes the row by its uuid, so it never ends a role another request made under the name since.
"""

import uuid
from typing import Final

from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import RoleRow
from catalog.schemas import RoleRecord


#: The relation naming who is in a role.
ASSIGNEE: Final = "assignee"

_COLUMNS: Final = (
    col(RoleRow.id),
    col(RoleRow.project),
    col(RoleRow.name),
    col(RoleRow.description),
    col(RoleRow.created_at),
    col(RoleRow.created_by),
)


def role_object(role_id: uuid.UUID | str) -> str:
    """The OpenFGA object of the role ``role_id``."""
    return f"role:{role_id}"


def assignees_of(role_id: uuid.UUID | str) -> str:
    """The userset naming everyone assigned the role ``role_id``."""
    return f"{role_object(role_id)}#{ASSIGNEE}"


async def create_role(session: AsyncSession, *, role_id: uuid.UUID, project: str, name: str, description: str | None, created_by: str) -> RoleRecord | None:
    """Insert the role ``role_id`` of ``project`` named ``name``, made by ``created_by`` at the database's time, and answer
    it; ``None`` when a standing role of the project holds the name, as a create racing this one may have just made it."""
    inserted = await session.exec(
        insert(RoleRow)
        .values(id=role_id, project=project, name=name, description=description, created_by=created_by)
        .on_conflict_do_nothing(index_elements=["project", "name"])
        .returning(*_COLUMNS)
    )
    row = inserted.mappings().first()
    return None if row is None else RoleRecord.model_validate(dict(row))


async def list_roles(session: AsyncSession, project: str) -> list[RoleRecord]:
    """Every standing role of ``project``, ordered by name."""
    rows = await session.exec(select(RoleRow).where(col(RoleRow.project) == project).order_by(col(RoleRow.name)))
    return [RoleRecord.model_validate(row.model_dump()) for row in rows]


async def read_role(session: AsyncSession, project: str, role_id: uuid.UUID | str) -> RoleRecord | None:
    """The standing role ``role_id`` of ``project``, or ``None`` when the project holds no role of that id."""
    try:
        wanted = uuid.UUID(str(role_id))
    except ValueError:
        return None
    row = (await session.exec(select(RoleRow).where(col(RoleRow.project) == project, col(RoleRow.id) == wanted))).first()
    return None if row is None else RoleRecord.model_validate(row.model_dump())


async def end_role(session: AsyncSession, role_id: uuid.UUID) -> bool:
    """Delete the role ``role_id``'s row; whether one stood."""
    ended = await session.exec(delete(RoleRow).where(col(RoleRow.id) == role_id).returning(col(RoleRow.id)))
    return ended.first() is not None
