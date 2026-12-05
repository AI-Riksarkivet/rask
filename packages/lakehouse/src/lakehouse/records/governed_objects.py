"""A governed table's or namespace's own row in the catalog's database (``rask.governed_objects``, ADR 0230 §1).

One row an object, keyed by the uuid the catalog minted for it (ADR 0173 §8): a rename keeps the row, and the object's
ending deletes it. EVERY TABLE HAS ONE from the door that brings it into being until its ending, and the row is the
table's location claim: the path it is the one table at, the name ``__manifest`` holds it under, and the step a request
owes while a change of that name is under way (``rask.data_directories`` rows are the claims on its data directories,
deleted with it). A NAMESPACE'S ROW IS WRITTEN by the first change that needs one (an arm of the protection, a drop, a
label's attach), and a namespace with no row is live and unprotected (ADR 0230 §13). An undrop returns the row to a live object's rather
than deleting it. ``dropped_as`` is the name a trashed object held when it was dropped, which an undrop addressed by name
finds it by. The catalog writes the row and maintenance reads it.
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, Text, Uuid, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from lakehouse.database import SCHEMA


__all__ = ["GovernedObjectRow", "ObjectKind", "OwedStep"]

#: What a row is of: a table, or a namespace.
type ObjectKind = Literal["table", "namespace"]


#: The step a request owes: a change of a live table's name (``create``, ``register``, ``rename``, ``deregister``), or a
#: drop's, an undrop's or a release's on a dropped object.
type OwedStep = Literal["create", "register", "rename", "deregister", "drop", "undrop", "release"]


class GovernedObjectRow(SQLModel, table=True):
    """One governed table or namespace, shaped as revisions 0011, 0012 and 0015 create it; its CHECKs hold each group of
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
    #: detach, an undrop's registration, or a release's revoke. While one is owed no other request acts on the object, and
    #: the catalog settles one left owed.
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
