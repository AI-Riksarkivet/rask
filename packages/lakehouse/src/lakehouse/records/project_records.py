"""The project registry: one row of ``rask.projects`` a tenant, in the catalog's database (ADR 0230).

A tenant exists while its row stands. The catalog owns the writes (``catalog.services.projects``); the row and its read
live here because maintenance reads the projects too, for its drift report and its tenancy rebuild.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, Text, false, func
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA


__all__ = ["ProjectRecord", "ProjectRow", "project_record", "standing_projects"]


class ProjectRow(SQLModel, table=True):
    """A tenant as the catalog's database keeps it, shaped as revision 0005 creates it."""

    __tablename__ = "projects"
    __table_args__ = ({"schema": SCHEMA},)

    id: str = RowField(sa_column=Column(Text, primary_key=True))
    created_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    created_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    protected: bool = RowField(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    protected_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: Who owns the project's declaration (``git``); ``None``, its own doors do.
    managed_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The principal key of the caller who started the project's delete, while that delete is unfinished ([[LH-576]]).
    deleting_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The one attempt running the delete, and since when: another delete takes it over only past the lease.
    deleting_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    deleting_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class ProjectRecord(BaseModel):
    """A tenant as its row holds it."""

    model_config = ConfigDict(frozen=True)

    id: str
    created_at: datetime
    created_by: str | None = None
    protected: bool = False
    protected_by: str | None = None
    managed_by: str | None = None
    #: From the start of its delete until the delete finishes the project is absent to every door but that delete.
    deleting_by: str | None = None

    @property
    def is_being_deleted(self) -> bool:
        """Whether a delete of the project has started and not finished."""
        return self.deleting_by is not None


def project_record(row: ProjectRow) -> ProjectRecord:
    """The tenant ``row`` keeps, as every reader reads it."""
    return ProjectRecord.model_validate(row.model_dump())


async def standing_projects(session: AsyncSession) -> list[ProjectRecord]:
    """Every project the registry holds, by id, those being deleted among them."""
    return [project_record(row) for row in await session.exec(select(ProjectRow).order_by(col(ProjectRow.id)))]
