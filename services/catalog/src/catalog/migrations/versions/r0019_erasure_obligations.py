"""The erasures the catalog was asked for, and the pending removal of the tags and branches that still hold erased rows.

An obligation is kept for good, also after its table is gone. A release is deleted once its tags and branches have been
dealt with. Records kept on the object store before this revision are not copied.

Revision ID: 0019
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

_OBLIGATIONS = "erasure_obligations"
_RELEASES = "erasure_releases"


def upgrade() -> None:
    op.create_table(
        _OBLIGATIONS,
        sa.Column("id", sa.Uuid, primary_key=True),
        # No foreign key: the obligation outlives the table's row.
        sa.Column("table_uuid", sa.Uuid, nullable=False),
        # The table's name and location when the erasure was asked for.
        sa.Column("table_name", sa.Text(collation="C"), nullable=False),
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        # The SHA-256 of the predicate's exact text, wiped at the release. The predicate itself is never stored.
        sa.Column("predicate_digest", sa.Text(collation="C"), nullable=True),
        sa.Column("retain_days", sa.Integer, nullable=False),
        # Each ref's head version when the obligation was recorded.
        sa.Column("refs", JSONB, nullable=False),
        sa.Column("requested_by", sa.Text, nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("follows", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.{_OBLIGATIONS}.id"), nullable=True),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("open_surfaces", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release", JSONB, nullable=True),
        sa.Column("late_derived", ARRAY(sa.Uuid), nullable=False, server_default=sa.text("'{}'::uuid[]")),
        sa.CheckConstraint("state IN ('open', 'released')", name="erasure_obligations_state"),
        sa.CheckConstraint("table_name <> '' AND location <> ''", name="erasure_obligations_named"),
        sa.CheckConstraint("retain_days >= 0", name="erasure_obligations_retain_days"),
        sa.CheckConstraint("jsonb_typeof(refs) = 'object' AND jsonb_typeof(open_surfaces) = 'array'", name="erasure_obligations_shapes"),
        sa.CheckConstraint(
            "(state = 'open') = (predicate_digest IS NOT NULL) AND (state = 'released') = (released_at IS NOT NULL)",
            name="erasure_obligations_settled",
        ),
        sa.CheckConstraint("predicate_digest ~ '^[0-9a-f]{64}$'", name="erasure_obligations_digest"),
        sa.CheckConstraint("release IS NULL OR state = 'released'", name="erasure_obligations_release"),
        sa.CheckConstraint("follows IS DISTINCT FROM id", name="erasure_obligations_follows_another"),
        schema=SCHEMA,
    )
    op.create_index("erasure_obligations_listing", _OBLIGATIONS, ["deadline", "id"], schema=SCHEMA)
    op.create_index("erasure_obligations_open_on", _OBLIGATIONS, ["table_uuid"], postgresql_where=sa.text("state = 'open'"), schema=SCHEMA)
    op.create_index("erasure_obligations_following", _OBLIGATIONS, ["follows"], postgresql_where=sa.text("follows IS NOT NULL"), schema=SCHEMA)
    op.create_table(
        _RELEASES,
        sa.Column("obligation", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.{_OBLIGATIONS}.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("table_uuid", sa.Uuid, nullable=False),
        sa.Column("table_name", sa.Text(collation="C"), nullable=False),
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        sa.Column("requested_by", sa.Text, nullable=True),
        sa.Column("notified", ARRAY(sa.Text), nullable=False),
        # The tags and branches that hold erased rows: tags first, then branches, the deepest first.
        sa.Column("refs", ARRAY(sa.Text(collation="C")), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("phase", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        # Written before anything is deleted, so a stopped release can go on: the tags to delete and the branches to create
        # again, parents first.
        sa.Column("tags", ARRAY(sa.Text(collation="C")), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("plan", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("last_error", sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column("claimed_by", sa.Text, nullable=True),
        sa.Column("claimed_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("phase IN ('pending', 'deleting', 'recreating')", name="erasure_releases_phase"),
        sa.CheckConstraint("table_name <> '' AND location <> ''", name="erasure_releases_named"),
        sa.CheckConstraint("cardinality(refs) > 0", name="erasure_releases_refs"),
        sa.CheckConstraint("jsonb_typeof(plan) = 'array'", name="erasure_releases_plan"),
        sa.CheckConstraint("(claimed_by IS NULL) = (claimed_since IS NULL)", name="erasure_releases_claim"),
        schema=SCHEMA,
    )
    op.create_index("erasure_releases_due", _RELEASES, ["due_at", "obligation"], schema=SCHEMA)
    op.create_index("erasure_releases_of_table", _RELEASES, ["table_uuid"], schema=SCHEMA)
    # Nobody may delete an obligation, and maintenance gets no grant, so it cannot end an erasure.
    grant("SELECT, INSERT, UPDATE", _OBLIGATIONS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _RELEASES, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
