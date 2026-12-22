"""A project's roles, as rows of `rask.roles`.

A role exists while its row stands. Grants name it by uuid, so a role made again under an old name inherits nothing. Its name
is unique within its project.
"""

import uuid
from collections.abc import Collection
from typing import Final

from lance_namespace import ConcurrentModificationError
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import RoleRow
from catalog.schemas import RoleRecord
from catalog.services.registries import GIT, Claim, judge_claim


#: The OpenFGA relation for who is in a role.
ASSIGNEE: Final = "assignee"

#: The OpenFGA relation for the people who may fill and empty a role. It puts nobody in the role.
OWNER: Final = "owner"

_COLUMNS: Final = (
    col(RoleRow.id),
    col(RoleRow.project),
    col(RoleRow.name),
    col(RoleRow.description),
    col(RoleRow.created_at),
    col(RoleRow.created_by),
    col(RoleRow.managed_by),
)


def role_object(role_id: uuid.UUID | str) -> str:
    """The role's OpenFGA object."""
    return f"role:{role_id}"


def assignees_of(role_id: uuid.UUID | str) -> str:
    """The OpenFGA userset of everyone in the role."""
    return f"{role_object(role_id)}#{ASSIGNEE}"


async def create_role(
    session: AsyncSession, *, role_id: uuid.UUID, project: str, name: str, description: str | None, created_by: str, managed_by: str | None = None
) -> RoleRecord | None:
    """Insert a role. `None` when a role of the project already has the name."""
    inserted = await session.exec(
        insert(RoleRow)
        .values(id=role_id, project=project, name=name, description=description, created_by=created_by, managed_by=managed_by)
        .on_conflict_do_nothing(index_elements=["project", "name"])
        .returning(*_COLUMNS)
    )
    row = inserted.mappings().first()
    return None if row is None else RoleRecord.model_validate(dict(row))


async def read_named(session: AsyncSession, project: str, name: str) -> RoleRecord | None:
    """The role of `project` named `name`, or `None`."""
    row = (await session.exec(select(RoleRow).where(col(RoleRow.project) == project, col(RoleRow.name) == name))).first()
    return None if row is None else RoleRecord.model_validate(row.model_dump())


async def claim_role(session: AsyncSession, *, stood: RoleRecord, claim: Claim, description: str | None) -> RoleRecord:
    """Mark the role `stood`, as the caller read it, as git's and replace its description with `description`.

    Raises:
        NotDeclaredByGitError: The claim does not adopt, and git does not declare the role.
        ConcurrentModificationError: The role ended, or passed between git and its doors, after the caller read it.
    """
    row = (await session.exec(select(RoleRow).where(col(RoleRow.id) == stood.id).with_for_update())).first()
    if row is None or (row.managed_by == GIT) != (stood.managed_by == GIT):
        raise ConcurrentModificationError(f"{role_object(stood.id)} changed while it was claimed; retry")
    judge_claim(row.managed_by, claim, obj=role_object(row.id))
    written = await session.exec(update(RoleRow).where(col(RoleRow.id) == row.id).values(managed_by=GIT, description=description).returning(*_COLUMNS))
    return RoleRecord.model_validate(dict(written.mappings().one()))


async def describe_role(session: AsyncSession, *, stood: RoleRecord, description: str | None) -> tuple[RoleRecord, RoleRecord] | None:
    """Give the role `stood`, as the caller read it, the description, and return it as it was and as it is now.

    `None` when the role does not exist. One that has the description already is not written.

    Raises:
        ConcurrentModificationError: The role passed between git and its doors after the caller read it.
    """
    row = (await session.exec(select(RoleRow).where(col(RoleRow.id) == stood.id).with_for_update())).first()
    if row is None:
        return None
    before = RoleRecord.model_validate(row.model_dump())
    if before.managed_by != stood.managed_by:
        raise ConcurrentModificationError(f"{role_object(stood.id)} changed while it was described; retry")
    if before.description == description:
        return before, before
    written = await session.exec(update(RoleRow).where(col(RoleRow.id) == stood.id).values(description=description).returning(*_COLUMNS))
    return before, RoleRecord.model_validate(dict(written.mappings().one()))


async def release_role(session: AsyncSession, role_id: uuid.UUID) -> RoleRecord | None:
    """Hand the role back from git to its project's role doors. `None` when it does not exist."""
    written = await session.exec(update(RoleRow).where(col(RoleRow.id) == role_id).values(managed_by=None).returning(*_COLUMNS))
    row = written.mappings().first()
    return None if row is None else RoleRecord.model_validate(dict(row))


async def release_declared(session: AsyncSession) -> list[uuid.UUID]:
    """Hand every role git declares back to its project's role doors, and return their ids, sorted."""
    released = await session.exec(update(RoleRow).where(col(RoleRow.managed_by) == GIT).values(managed_by=None).returning(col(RoleRow.id)))
    return sorted(released.scalars())


async def declared_roles(session: AsyncSession, *, project: str | None = None, among: Collection[uuid.UUID] = ()) -> list[RoleRecord]:
    """The roles git declares, by name: those of `project` where it is given, else those in `among`."""
    scope = col(RoleRow.project) == project if project is not None else col(RoleRow.id).in_(list(among))
    rows = await session.exec(select(RoleRow).where(scope, col(RoleRow.managed_by) == GIT).order_by(col(RoleRow.name)))
    return [RoleRecord.model_validate(row.model_dump()) for row in rows]


async def list_roles(session: AsyncSession, project: str) -> list[RoleRecord]:
    """Every role of `project`, by name."""
    rows = await session.exec(select(RoleRow).where(col(RoleRow.project) == project).order_by(col(RoleRow.name)))
    return [RoleRecord.model_validate(row.model_dump()) for row in rows]


async def projects_of(session: AsyncSession, role_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The project of each role in `role_ids`. A role that does not exist is left out.

    The query runs even for no ids, so that a caller cannot tell from the time taken whether a principal holds a role.
    """
    rows = await session.exec(select(col(RoleRow.id), col(RoleRow.project)).where(col(RoleRow.id).in_(sorted(role_ids))))
    return dict(rows.all())


async def read_role(session: AsyncSession, project: str, role_id: uuid.UUID | str) -> RoleRecord | None:
    """The role `role_id` of `project`, or `None`, also for an id that is no uuid."""
    try:
        wanted = uuid.UUID(str(role_id))
    except ValueError:
        return None
    row = (await session.exec(select(RoleRow).where(col(RoleRow.project) == project, col(RoleRow.id) == wanted))).first()
    return None if row is None else RoleRecord.model_validate(row.model_dump())


async def end_role(session: AsyncSession, role_id: uuid.UUID) -> bool:
    """Delete the role's row. `False` when there was none."""
    ended = await session.exec(delete(RoleRow).where(col(RoleRow.id) == role_id).returning(col(RoleRow.id)))
    return ended.first() is not None
