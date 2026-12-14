"""A governed table's or namespace's own row in the catalog's database (``rask.governed_objects``, ADR 0230 §1).

One row an object, keyed by the uuid the catalog minted for it (ADR 0173 §8): a rename keeps the row, and the object's
ending deletes it. EVERY TABLE HAS ONE from the door that brings it into being until its ending, and the row is the
table's location claim: the path it is the one table at, the name ``__manifest`` holds it under, and the step a request
owes while a change of that name is under way (``rask.data_directories`` rows are the claims on its data directories,
deleted with it). A NAMESPACE'S ROW IS WRITTEN by the first change that needs one (an arm of the protection, a drop, a
label's attach, a cascade's fence), and a namespace with no row is live and unprotected (ADR 0230 §13). An undrop returns the row to a live object's rather
than deleting it. ``dropped_as`` is the name a trashed object held when it was dropped, which an undrop addressed by name
finds it by. The catalog writes the row and maintenance reads it.
"""

import uuid
from datetime import datetime
from typing import Any, Final, Literal

import psycopg
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, Text, Uuid, exists, false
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

#: The server's answer to a row naming an object whose row is gone.
_NO_OBJECT_ROW: Final = "23503"

#: What a row is of: a table, or a namespace.
type ObjectKind = Literal["table", "namespace"]


#: The step a request owes: a change of a live table's name (``create``, ``register``, ``rename``, ``deregister``), a
#: drop's, an undrop's or a release's on a dropped object, or the drift repair's judgement of a live namespace
#: (``judge``, revision 0032).
type OwedStep = Literal["create", "register", "rename", "deregister", "drop", "undrop", "release", "judge"]


class GovernedObjectRow(SQLModel, table=True):
    """One governed table or namespace, shaped as revisions 0011, 0012, 0015, 0029 and 0032 create it; its CHECKs hold each group of
    columns together (an armed protection names who armed it, a dropped object has a deadline and a name, a table's row
    holds its claim and a namespace's none)."""

    __tablename__ = "governed_objects"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    kind: ObjectKind = Field(sa_column=Column(Text, nullable=False))
    protected: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: Who armed the protection, the OpenFGA user they are; set exactly while it is armed.
    protected_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: When the drop committed: set exactly while the object is in the trash.
    dropped_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Until when an undrop restores it, stamped at the drop, so no later change of a grace period shortens it.
    deadline: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    dropped_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The canonical name it was dropped under.
    dropped_as: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: Where a table has its bytes; none for a namespace and a declared-only table.
    location: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The namespace it was dropped from.
    namespace_uuid: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: The namespace whose recoverable cascade dropped it, that namespace's own row included.
    cascade: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: A namespace's properties: their only copy once its ``__manifest`` row is gone.
    properties: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    #: Bytes to delete, never to restore: what a destroying drop left.
    residue: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: The id of the drop that trashed it, which that drop's announcements and its keyed resend are found by.
    drop_id: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The step a request claimed the row for and has not confirmed: a change of a table's name in ``__manifest``, a drop's
    #: detach, an undrop's registration, a release's revoke, or the drift repair's judgement of a namespace. While one is
    #: owed no other request acts on the object, and the catalog settles one left owed.
    owed_step: OwedStep | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The request that owes the step, and since when.
    owed_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owed_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: When its grants were revoked, past the deadline.
    released_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: How many times the purge declined it, which orders the purge's queue, and when and why it last did, which an
    #: operator reads from the row: no door answers them.
    refusals: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    refused_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    refusal: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: A table's location, decoded, with no trailing slash: what no other table may hold, contain or lie beneath.
    claimed_path: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: The canonical id ``__manifest`` holds a table under, or held it under last while it is in the trash.
    name: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: Whether the catalog chose a table's directory (``<namespace root>/<uuid>``), or a registrar brought it.
    catalog_laid_out: bool | None = Field(default=None, sa_column=Column(Boolean, nullable=True))
    #: Moved by every change of the table the location is held for: a door acting on a resolution compares it.
    revision: int = Field(default=1, sa_column=Column(BigInteger, nullable=False, server_default="1"))
    #: What a step owed on the row needs to be finished with no request left: a rename's destination and parent edges.
    owed_detail: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    #: The request whose cascade is dropping the namespace, raised before the cascade lists what it holds, and since when:
    #: a create under it is refused while it holds, for a request's lease.
    cascade_fence: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    cascade_fenced_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class NamespaceRow(BaseModel):
    """A namespace's row as a read found it: whether it is in the trash, and the step a request owes on it."""

    model_config = ConfigDict(frozen=True)

    dropped: bool
    owed_step: OwedStep | None

    @property
    def keeps_its_grants(self) -> bool:
        """Whether the row keeps the namespace's grants once no index records the namespace, as a drift report reads it.

        A recoverable drop keeps them for its undrop, and a step owed on the row (a drop's, an undrop's, a release's, or
        the drift repair's judgement) is its request's or the catalog's timer's to finish, the grants with it."""
        return self.dropped or self.owed_step is not None


async def namespace_rows(session: AsyncSession) -> dict[str, NamespaceRow]:
    """The row of every namespace that has one, by uuid; one statement."""
    found = await session.exec(select(GovernedObjectRow).where(col(GovernedObjectRow.kind) == "namespace"))
    return {str(row.object_uuid): NamespaceRow(dropped=row.dropped_at is not None, owed_step=row.owed_step) for row in found.all()}


def standing(object_uuid: uuid.UUID) -> ColumnElement[bool]:
    """Whether the object ``object_uuid`` still has its row, the guard of a write of a row beneath it."""
    return exists().where(col(GovernedObjectRow.object_uuid) == object_uuid)


async def hold_standing(session: AsyncSession, object_uuid: uuid.UUID) -> bool:
    """Whether the object ``object_uuid`` still has its row, which the session's transaction then holds against its
    ending until it ends (``FOR KEY SHARE``, the lock a foreign key's check takes): rows written beneath it in that
    transaction are never refused for a row deleted under them, and an ending waits for them and deletes them with it."""
    held = select(GovernedObjectRow.object_uuid).where(col(GovernedObjectRow.object_uuid) == object_uuid).with_for_update(key_share=True)
    return (await session.exec(held)).first() is not None


async def written_while_it_stands(session: AsyncSession, statement: ReturningInsert[uuid.UUID]) -> bool:
    """Run ``statement``, an upsert of a row beneath an object's row whose rows it selects under :func:`standing` and
    returns, and answer whether it wrote one. ``False`` when the object's row is gone, and nothing is written: ended
    before the statement read it, the guard selects nothing; ended while the statement waited on that row, which a
    write of the row's own ending holds until it commits, the row's foreign key refuses it (measured, Postgres 16 under
    READ COMMITTED: the guard still saw the row). The refusal ends only the statement's savepoint, so the transaction
    it runs in goes on."""
    try:
        async with session.begin_nested():
            written = await session.exec(statement)
            return written.first() is not None
    except sa_exc.IntegrityError as exc:
        if isinstance(exc.orig, psycopg.Error) and exc.orig.sqlstate == _NO_OBJECT_ROW:
            return False
        raise
