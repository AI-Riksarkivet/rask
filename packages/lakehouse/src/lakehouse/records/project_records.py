"""The projects, as rows of `rask.projects` in the catalog's database. Only the catalog writes them."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, Index, Text, false, func
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA


__all__ = ["ProjectRecord", "ProjectRow", "project_record", "standing_projects"]


class ProjectRow(SQLModel, table=True):
    """A project's row."""

    __tablename__ = "projects"
    __table_args__ = (Index("projects_listing", "created_at", "id"), {"schema": SCHEMA})

    id: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    created_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    created_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    protected: bool = RowField(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    protected_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: `git` where the project is declared in git, or `None` where it is managed through the API.
    managed_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The principal who started the project's delete, until the delete is finished.
    deleting_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The attempt that runs the delete, and since when. Another one can take over after the lease.
    deleting_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    deleting_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class ProjectRecord(BaseModel):
    """A project."""

    model_config = ConfigDict(frozen=True)

    id: str
    created_at: datetime
    created_by: str | None = None
    protected: bool = False
    protected_by: str | None = None
    managed_by: str | None = None
    #: Set while the project is being deleted. Every request but that delete must then treat the project as absent.
    deleting_by: str | None = None

    @property
    def is_being_deleted(self) -> bool:
        """Whether a delete of the project has started and not finished."""
        return self.deleting_by is not None


def project_record(row: ProjectRow) -> ProjectRecord:
    """The project a row holds."""
    return ProjectRecord.model_validate(row.model_dump())


async def standing_projects(session: AsyncSession) -> list[ProjectRecord]:
    """Every project by id, including those being deleted."""
    return [project_record(row) for row in await session.exec(select(ProjectRow).order_by(col(ProjectRow.id)))]
