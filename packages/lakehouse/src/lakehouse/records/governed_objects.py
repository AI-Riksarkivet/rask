"""The row of a table or a namespace in the catalog's database (`rask.governed_objects`), keyed by its uuid.

A rename keeps the row. A dropped object keeps it too, until its bytes and records are deleted. Every table has a row,
which is also its claim on its location. A namespace gets one with the first change that needs it, so a namespace with no
row exists and is not protected. Only the catalog writes these rows.
"""

import uuid
from datetime import datetime
from typing import Any, Final, Literal

import psycopg
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Index, Integer, Text, Uuid, exists, false, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql.dml import ReturningInsert
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Field, SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA


__all__ = [
    "GovernedObjectRow",
    "NamespaceRow",
    "ObjectKind",
    "OwedStep",
    "hold_standing",
    "namespace_rows",
    "standing",
    "written_while_it_stands",
]

#: Postgres's code for a foreign key violation.
_NO_OBJECT_ROW: Final = "23503"

type ObjectKind = Literal["table", "namespace"]


#: A step that has begun on an object and is not finished. `release` revokes the grants of a dropped object, and `judge`
#: is the drift repair deciding whether a namespace still exists, or writing its lost link.
type OwedStep = Literal["create", "register", "rename", "deregister", "drop", "undrop", "release", "judge"]


class GovernedObjectRow(SQLModel, table=True):
    """One table or namespace. The table's CHECKs keep columns that belong together set or empty together."""

    __tablename__ = "governed_objects"
    __table_args__ = (
        Index("governed_objects_claimed_path", "claimed_path", unique=True),
        Index("governed_objects_owed", "owed_since", postgresql_where=text("owed_step IS NOT NULL")),
        Index("governed_objects_purge_due", "refusals", "deadline", "object_uuid", postgresql_where=text("released_at IS NOT NULL")),
        Index("governed_objects_release_due", "refusals", "deadline", "object_uuid", postgresql_where=text("dropped_at IS NOT NULL AND released_at IS NULL")),
        Index(
            "governed_objects_standing_tables_by_name",
            "name",
            "object_uuid",
            postgresql_include=["owed_step"],
            postgresql_where=text("kind = 'table' AND dropped_at IS NULL"),
        ),
        Index("governed_objects_trash_by_cascade", "cascade", postgresql_where=text("cascade IS NOT NULL")),
        Index("governed_objects_trash_by_name", "dropped_as", "object_uuid", postgresql_where=text("dropped_at IS NOT NULL")),
        {"schema": SCHEMA},
    )

    object_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    kind: ObjectKind = Field(sa_column=Column(Text, nullable=False))
    protected: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: The OpenFGA user who protected it.
    protected_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: Set exactly while the object is in the trash.
    dropped_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Until when it can be restored. Set at the drop, so a later change of the grace period does not move it.
    deadline: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    dropped_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The canonical name it had when it was dropped.
    dropped_as: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: Where a table has its bytes. None for a namespace, and for a table that was declared and never written.
    location: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The namespace it was dropped from.
    namespace_uuid: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: The namespace whose cascade dropped it. That namespace's own row names itself.
    cascade: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: A dropped namespace's properties, of which this is the only copy.
    properties: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    #: True where the drop was final, and only the purge of the bytes is left.
    residue: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: The id of the drop, by which its events and a repeated request find it.
    drop_id: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The unfinished step on the object, if any. No other request may act on the object until it is done. The catalog
    #: finishes a step whose request stopped.
    owed_step: OwedStep | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The request that began the step, and when.
    owed_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owed_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: When the grants on it were revoked, after the deadline.
    released_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: How often the purge refused it, which puts it later in the queue, and when and why it last did. No endpoint
    #: returns these: they are for an operator who reads the row.
    refusals: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    refused_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    refusal: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: A table's location, decoded and with no trailing slash. No other table's may equal it, contain it or lie beneath.
    claimed_path: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: A table's canonical id. For a dropped table, the last one it had.
    name: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: True where the catalog chose a table's directory, false where the table was registered at one.
    catalog_laid_out: bool | None = Field(default=None, sa_column=Column(Boolean, nullable=True))
    #: Grows with every drop, restore and change of name, so that a request can tell that none came since it read the row.
    revision: int = Field(default=1, sa_column=Column(BigInteger, nullable=False, server_default="1"))
    #: What is needed to finish the step without its request: for a rename, the new name and its parents in OpenFGA.
    owed_detail: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    #: The request that is dropping the namespace, on its own or with everything in it, and since when. Creates in the
    #: namespace, other drops of it and its protection are refused meanwhile, for at most a request's lease.
    cascade_fence: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    cascade_fenced_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class NamespaceRow(BaseModel):
    """What a drift report needs from a namespace's row."""

    model_config = ConfigDict(frozen=True)

    dropped: bool
    owed_step: OwedStep | None

    @property
    def keeps_its_grants(self) -> bool:
        """Whether the grants on the namespace must stay although no index lists it any more.

        They do while it can be restored, and while a step on it is unfinished.
        """
        return self.dropped or self.owed_step is not None


async def namespace_rows(session: AsyncSession) -> dict[str, NamespaceRow]:
    """Every namespace that has a row, by uuid."""
    found = await session.exec(select(GovernedObjectRow).where(col(GovernedObjectRow.kind) == "namespace"))
    return {str(row.object_uuid): NamespaceRow(dropped=row.dropped_at is not None, owed_step=row.owed_step) for row in found.all()}


def standing(object_uuid: uuid.UUID) -> ColumnElement[bool]:
    """An SQL condition that is true while the object has its row."""
    return exists().where(col(GovernedObjectRow.object_uuid) == object_uuid)


async def hold_standing(session: AsyncSession, object_uuid: uuid.UUID) -> bool:
    """Lock the object's row against deletion until the transaction ends. False where it has no row.

    Rows that refer to the object can then be written safely in this transaction, and a deletion waits for them.
    """
    # `FOR KEY SHARE`, which several transactions can hold at once. Without `read` it would be `FOR NO KEY UPDATE`.
    held = select(GovernedObjectRow.object_uuid).where(col(GovernedObjectRow.object_uuid) == object_uuid).with_for_update(read=True, key_share=True)
    return (await session.exec(held)).first() is not None


async def written_while_it_stands(session: AsyncSession, statement: ReturningInsert[uuid.UUID]) -> bool:
    """Run an upsert of a row that refers to an object, and say whether it wrote one. False where the object has no row.

    The statement must have `standing` as a condition and return what it writes. The condition alone does not cover an
    object deleted while the statement waits for its row (Postgres 16, READ COMMITTED). The foreign key refuses that
    write, and only the savepoint is rolled back, so the caller's transaction goes on.
    """
    try:
        async with session.begin_nested():
            written = await session.exec(statement)
            return written.first() is not None
    except sa_exc.IntegrityError as exc:
        if isinstance(exc.orig, psycopg.Error) and exc.orig.sqlstate == _NO_OBJECT_ROW:
            return False
        raise
