"""A project's roles, rows of ``rask.roles`` in the catalog's database ([[LH-557]], ADR 0230).

A role exists while its row stands: the role doors write the role's ``project`` edge in OpenFGA and its row
(`catalog.api.v1.endpoints.roles`). The row holds the role's uuid, its OpenFGA object (``role:<uuid>``), so a role made
again under a name an ended role held is another object and inherits nothing. A name is unique in its project by the
table's constraint, so of two creates of one name the database admits one and the other is told the name is taken; an
ending deletes the row by its uuid, so it never ends a role another request made under the name since.

A role the estate's declaration holds carries ``managed_by: git`` (ADR 0235): written with the row when the declaring
identity makes it, set on a standing role only by a create that adopts it (:func:`claim_role`), and cleared by its
release (:func:`release_role`) or, once git names no declaring identity, by the converge (:func:`release_declared`).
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


#: The relation naming who is in a role.
ASSIGNEE: Final = "assignee"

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
    """The OpenFGA object of the role ``role_id``."""
    return f"role:{role_id}"


def assignees_of(role_id: uuid.UUID | str) -> str:
    """The userset naming everyone assigned the role ``role_id``."""
    return f"{role_object(role_id)}#{ASSIGNEE}"


async def create_role(  # noqa: PLR0913 — a role's row, column by column
    session: AsyncSession, *, role_id: uuid.UUID, project: str, name: str, description: str | None, created_by: str, managed_by: str | None = None
) -> RoleRecord | None:
    """Insert the role ``role_id`` of ``project`` named ``name``, made by ``created_by`` at the database's time and
    declared by ``managed_by``, and answer it; ``None`` when a standing role of the project holds the name, as a create
    racing this one may have just made it."""
    inserted = await session.exec(
        insert(RoleRow)
        .values(id=role_id, project=project, name=name, description=description, created_by=created_by, managed_by=managed_by)
        .on_conflict_do_nothing(index_elements=["project", "name"])
        .returning(*_COLUMNS)
    )
    row = inserted.mappings().first()
    return None if row is None else RoleRecord.model_validate(dict(row))


async def read_named(session: AsyncSession, project: str, name: str) -> RoleRecord | None:
    """The standing role of ``project`` named ``name``, or ``None`` when no role of it holds the name."""
    row = (await session.exec(select(RoleRow).where(col(RoleRow.project) == project, col(RoleRow.name) == name))).first()
    return None if row is None else RoleRecord.model_validate(row.model_dump())


async def claim_role(session: AsyncSession, *, stood: RoleRecord, claim: Claim, description: str | None) -> RoleRecord:
    """Claim for git the role ``stood``, as the caller read and judged it, and give it the claim's ``description``, none
    where it names none: a role git does not declare is marked only by a claim that adopts. The row is locked and must
    be the one read, under the mark read, so what the caller judged of it is what this marks.

    Raises:
        NotDeclaredByGitError: The claim does not adopt, and git does not declare the role; nothing was changed.
        ConcurrentModificationError: The role ended, or its mark changed, after it was read; nothing was changed.
    """
    row = (await session.exec(select(RoleRow).where(col(RoleRow.id) == stood.id).with_for_update())).first()
    if row is None or (row.managed_by == GIT) != (stood.managed_by == GIT):
        raise ConcurrentModificationError(f"{role_object(stood.id)} changed while it was claimed; retry")
    judge_claim(row.managed_by, claim, obj=role_object(row.id))
    written = await session.exec(update(RoleRow).where(col(RoleRow.id) == row.id).values(managed_by=GIT, description=description).returning(*_COLUMNS))
    return RoleRecord.model_validate(dict(written.mappings().one()))


async def release_role(session: AsyncSession, role_id: uuid.UUID) -> RoleRecord | None:
    """Hand the role ``role_id`` back to its project's role doors; the role as written, or ``None`` when none stands."""
    written = await session.exec(update(RoleRow).where(col(RoleRow.id) == role_id).values(managed_by=None).returning(*_COLUMNS))
    row = written.mappings().first()
    return None if row is None else RoleRecord.model_validate(dict(row))


async def release_declared(session: AsyncSession) -> list[uuid.UUID]:
    """Hand every role git declares back to its project's role doors; their ids, sorted."""
    released = await session.exec(update(RoleRow).where(col(RoleRow.managed_by) == GIT).values(managed_by=None).returning(col(RoleRow.id)))
    return sorted(released.scalars())


async def declared_roles(session: AsyncSession, *, project: str | None = None, among: Collection[uuid.UUID] = ()) -> list[RoleRecord]:
    """The standing roles git declares, of ``project`` where one is given, else those of ``among``; ordered by name."""
    scope = col(RoleRow.project) == project if project is not None else col(RoleRow.id).in_(list(among))
    rows = await session.exec(select(RoleRow).where(scope, col(RoleRow.managed_by) == GIT).order_by(col(RoleRow.name)))
    return [RoleRecord.model_validate(row.model_dump()) for row in rows]


async def list_roles(session: AsyncSession, project: str) -> list[RoleRecord]:
    """Every standing role of ``project``, ordered by name."""
    rows = await session.exec(select(RoleRow).where(col(RoleRow.project) == project).order_by(col(RoleRow.name)))
    return [RoleRecord.model_validate(row.model_dump()) for row in rows]


async def projects_of(session: AsyncSession, role_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The project of each standing role of ``role_ids``, by role; a role with no row stands nowhere and is left out.

    The query runs for no role too (an empty ``IN`` matches nothing), so a caller of the names door cannot tell by its
    time whether a principal it asked about holds a role."""
    rows = await session.exec(select(col(RoleRow.id), col(RoleRow.project)).where(col(RoleRow.id).in_(sorted(role_ids))))
    return dict(rows.all())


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
