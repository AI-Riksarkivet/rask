"""A governed table's or namespace's own row in the catalog's database (``rask.governed_objects``, ADR 0230 §1).

One row an object that has protection or trash state, keyed by the uuid the catalog minted for it (ADR 0173 §8): a rename
keeps the row, and the object's ending deletes it. Nothing is migrated into the table, so an object with no row is live
and unprotected (ADR 0230 §13), and a row is written by the first change that needs one: an arm of the protection, a
drop, or a branch a recoverable delete hides (``rask.hidden_branches`` rows are its children, deleted with it). An undrop
returns the row to a live object's rather than deleting it. No column holds a name the object is reached by;
``dropped_as`` is the name a trashed object held when it was dropped, which an undrop addressed by name finds it by.
The catalog writes the row and maintenance reads it.
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import Boolean, Column, DateTime, Integer, Text, Uuid, false
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from lakehouse.database import SCHEMA


__all__ = ["GovernedObjectRow", "ObjectKind", "OwedStep"]

#: What a row is of: a table, or a namespace.
type ObjectKind = Literal["table", "namespace"]


#: The step a request owes on a dropped object.
type OwedStep = Literal["drop", "undrop", "release"]


class GovernedObjectRow(SQLModel, table=True):
    """One governed table or namespace, shaped as revisions 0011 and 0012 create it; its CHECKs hold each group of
    columns together (an armed protection names who armed it, a dropped object has a deadline and a name)."""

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
    #: The step a request claimed the row for and has not confirmed: a drop's detach, an undrop's registration, or a
    #: release's revoke. While one is owed no other request acts on the object, and the catalog settles one left owed.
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
