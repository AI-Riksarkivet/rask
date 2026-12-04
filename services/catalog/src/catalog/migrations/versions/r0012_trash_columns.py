"""A governed object's row holds its trash: when it was dropped, until when an undrop restores it, and what the drop kept
of it (ADR 0230 §1).

Revision ID: 0012
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_TABLE = "governed_objects"


def upgrade() -> None:
    for column in (
        sa.Column("dropped_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dropped_by", sa.Text, nullable=True),
        # Compared by code point, as every key a listing pages by is (revision 0006).
        sa.Column("dropped_as", sa.Text(collation="C"), nullable=True),
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("namespace_uuid", sa.Uuid, nullable=True),
        sa.Column("cascade", sa.Uuid, nullable=True),
        sa.Column("properties", postgresql.JSONB, nullable=True),
        sa.Column("residue", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("drop_id", sa.Text, nullable=True),
        sa.Column("owed_step", sa.Text, nullable=True),
        sa.Column("owed_by", sa.Text, nullable=True),
        sa.Column("owed_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refusals", sa.Integer, nullable=False, server_default="0"),
        sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refusal", sa.Text, nullable=True),
    ):
        op.add_column(_TABLE, column, schema=SCHEMA)
    for name, condition in (
        # A dropped object has a deadline and the name it was dropped under, and a live one has neither.
        ("governed_objects_dropped_until", "(dropped_at IS NULL) = (deadline IS NULL) AND (dropped_at IS NULL) = (dropped_as IS NULL)"),
        # Only a dropped object is released, refused by the purge, or residue.
        ("governed_objects_trash_state", "dropped_at IS NOT NULL OR (released_at IS NULL AND refusals = 0 AND NOT residue)"),
        # A drop ends the protection it overrode or found off, so no trashed object is protected.
        ("governed_objects_dropped_unprotected", "dropped_at IS NULL OR NOT protected"),
        # A step is owed by one request, since one instant, and only on a dropped object.
        ("governed_objects_owed_step", "owed_step IN ('drop', 'undrop', 'release')"),
        ("governed_objects_owed_by", "(owed_step IS NULL) = (owed_by IS NULL) AND (owed_step IS NULL) = (owed_since IS NULL)"),
        ("governed_objects_owed_dropped", "owed_step IS NULL OR dropped_at IS NOT NULL"),
        ("governed_objects_properties_object", "properties IS NULL OR jsonb_typeof(properties) = 'object'"),
        ("governed_objects_refusals", "refusals >= 0"),
    ):
        op.create_check_constraint(name, _TABLE, condition, schema=SCHEMA)
    # Each index's predicate is its readers' filter, so a live object's row is in none of them.
    dropped, unreleased, released = (
        sa.text("dropped_at IS NOT NULL"),
        sa.text("dropped_at IS NOT NULL AND released_at IS NULL"),
        sa.text("released_at IS NOT NULL"),
    )
    # An undrop and a tasks door find a trashed object by the name it was dropped under, and a warehouse's trash is read
    # by its id's prefix and paged by this key.
    op.create_index("governed_objects_trash_by_name", _TABLE, ["dropped_as", "object_uuid"], schema=SCHEMA, postgresql_where=dropped)
    # A namespace's undrop restores what its cascade dropped.
    op.create_index("governed_objects_trash_by_cascade", _TABLE, ["cascade"], schema=SCHEMA, postgresql_where=sa.text("cascade IS NOT NULL"))
    # The release and the purge take the least refused first, then the longest due.
    op.create_index("governed_objects_release_due", _TABLE, ["refusals", "deadline", "object_uuid"], schema=SCHEMA, postgresql_where=unreleased)
    op.create_index("governed_objects_purge_due", _TABLE, ["refusals", "deadline", "object_uuid"], schema=SCHEMA, postgresql_where=released)
    # The catalog's sweep of steps a door left owed.
    op.create_index("governed_objects_owed", _TABLE, ["owed_since"], schema=SCHEMA, postgresql_where=sa.text("owed_step IS NOT NULL"))
    # Least privilege, reviewed with the columns: maintenance reads the trash to judge what its passes leave alone and
    # what is due for release and purge, and changes nothing here; every change is the catalog's, at its own doors.
    grant("SELECT", _TABLE, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
