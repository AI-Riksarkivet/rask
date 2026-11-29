"""The catalog's rows in its own database, schema ``rask`` (ADR 0230): one table model a table, shaped as its migration
in ``catalog.migrations`` creates it."""

import uuid
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import BigInteger, Column, DateTime, Text, UniqueConstraint, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from lakehouse.database import SCHEMA


__all__ = ["ROLE_NAME_IN_PROJECT", "ContractRow", "DeclaredGrantRow", "PrincipalRow", "RoleRow"]
#: The constraint holding a role's name unique in its project.
ROLE_NAME_IN_PROJECT: Final = "roles_project_name"


class PrincipalRow(SQLModel, table=True):
    """A principal the estate admin offboarded: written once by the offboarding door, never updated or deleted, so it
    carries no ``updated_at``. ``deleted_at`` is the database's clock (``DEFAULT now()``), read back with the insert."""

    __tablename__ = "principals"
    __table_args__ = ({"schema": SCHEMA},)

    principal: str = Field(sa_column=Column(Text, primary_key=True))
    #: Held to these two by the table's CHECK as well.
    kind: Literal["person", "service"] = Field(sa_column=Column(Text, nullable=False))
    deleted_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    deleted_by: str = Field(sa_column=Column(Text, nullable=False))


class RoleRow(SQLModel, table=True):
    """A project's standing role: inserted by the role door, deleted by the role's ending, never updated. Its uuid is its
    OpenFGA object (``role:<uuid>``); its name is unique in its project (:data:`ROLE_NAME_IN_PROJECT`), so of two creates
    of one name the database admits one. ``created_at`` is the database's clock, read back with the insert."""

    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("project", "name", name=ROLE_NAME_IN_PROJECT), {"schema": SCHEMA})

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    project: str = Field(sa_column=Column(Text, nullable=False))
    name: str = Field(sa_column=Column(Text, nullable=False))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    created_by: str = Field(sa_column=Column(Text, nullable=False))


class ContractRow(SQLModel, table=True):
    """The data contract a table holds (ADR 0212): its ODCS document as its owner set it, inserted by the first set,
    replaced by each later one, deleted by the contract's delete door and by the table's ending. ``version`` is the
    row's own compare: a set reads it and replaces the row only while it is still the one it read, so of two sets at once
    one lands (it is no part of the document, whose own ``version`` is the contract's semver)."""

    __tablename__ = "contracts"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    document: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    version: int = Field(sa_column=Column(BigInteger, nullable=False))
    set_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class DeclaredGrantRow(SQLModel, table=True):
    """A tuple the declaration converge wrote, recorded before it wrote it and removed once it revoked it (ADR 0206): the
    whole row is its identity, so a second record of one tuple is the first. A tuple of the same shape made at a door has
    no row, so the converge never takes it back."""

    __tablename__ = "declared_grants"
    __table_args__ = ({"schema": SCHEMA},)

    object: str = Field(sa_column=Column(Text, primary_key=True))
    relation: str = Field(sa_column=Column(Text, primary_key=True))
    grantee: str = Field(sa_column=Column(Text, primary_key=True))
