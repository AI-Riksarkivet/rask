"""A dropped table's or namespace's row says when it was dropped, until when it can be restored, and what a restore needs.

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
        ("governed_objects_dropped_until", "(dropped_at IS NULL) = (deadline IS NULL) AND (dropped_at IS NULL) = (dropped_as IS NULL)"),
        ("governed_objects_trash_state", "dropped_at IS NOT NULL OR (released_at IS NULL AND refusals = 0 AND NOT residue)"),
        ("governed_objects_dropped_unprotected", "dropped_at IS NULL OR NOT protected"),
        # The step a stopped request left undone, for the catalog's timer to finish.
        ("governed_objects_owed_step", "owed_step IN ('drop', 'undrop', 'release')"),
        ("governed_objects_owed_by", "(owed_step IS NULL) = (owed_by IS NULL) AND (owed_step IS NULL) = (owed_since IS NULL)"),
        ("governed_objects_owed_dropped", "owed_step IS NULL OR dropped_at IS NOT NULL"),
        ("governed_objects_properties_object", "properties IS NULL OR jsonb_typeof(properties) = 'object'"),
        ("governed_objects_refusals", "refusals >= 0"),
    ):
        op.create_check_constraint(name, _TABLE, condition, schema=SCHEMA)
    dropped, unreleased, released = (
        sa.text("dropped_at IS NOT NULL"),
        sa.text("dropped_at IS NOT NULL AND released_at IS NULL"),
        sa.text("released_at IS NOT NULL"),
    )
    op.create_index("governed_objects_trash_by_name", _TABLE, ["dropped_as", "object_uuid"], schema=SCHEMA, postgresql_where=dropped)
    op.create_index("governed_objects_trash_by_cascade", _TABLE, ["cascade"], schema=SCHEMA, postgresql_where=sa.text("cascade IS NOT NULL"))
    # The least refused comes first, so an object that keeps failing does not hold up the others.
    op.create_index("governed_objects_release_due", _TABLE, ["refusals", "deadline", "object_uuid"], schema=SCHEMA, postgresql_where=unreleased)
    op.create_index("governed_objects_purge_due", _TABLE, ["refusals", "deadline", "object_uuid"], schema=SCHEMA, postgresql_where=released)
    op.create_index("governed_objects_owed", _TABLE, ["owed_since"], schema=SCHEMA, postgresql_where=sa.text("owed_step IS NOT NULL"))
    grant("SELECT", _TABLE, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
