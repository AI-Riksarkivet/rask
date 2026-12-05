"""An erasure obligation and the release of what pins its residual are rows (ADR 0230 §1, ADR 0163, ADR 0138).

An obligation is the record of a request the catalog accepted, so it is kept past its table's end: no row of
``rask.governed_objects`` holds it, and nothing deletes it. One naming another in ``follows`` names a recorded obligation
(the foreign key), and the obligations following one are found by walking that key down.

A release is a row under its obligation, keyed by the obligation's id, written in the transaction that releases the
obligation and owes its notices, so an obligation is released with its release recorded and its people owed their notice,
or not at all. The release tick finds what is due by ``due_at`` and takes a release over under a token of its own and an
instant on the database's clock (``claimed_by``, ``claimed_since``) before it acts on the table's refs; the release's row
is deleted once its refs are released.

Nothing is migrated (ADR 0230 §13): the obligations and releases the control root kept are not read again.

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
        # The table's uuid, which no rename changes; no foreign key, since the obligation outlives the table's row.
        sa.Column("table_uuid", sa.Uuid, nullable=False),
        # The table's name and dataset root when the erasure was asked of it.
        sa.Column("table_name", sa.Text(collation="C"), nullable=False),
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        # SHA-256 of the predicate's exact text while open; wiped at the release (ADR 0163).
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
        # Open holds the digest and no release instant; released holds the instant and no digest.
        sa.CheckConstraint(
            "(state = 'open') = (predicate_digest IS NOT NULL) AND (state = 'released') = (released_at IS NOT NULL)",
            name="erasure_obligations_settled",
        ),
        sa.CheckConstraint("predicate_digest ~ '^[0-9a-f]{64}$'", name="erasure_obligations_digest"),
        sa.CheckConstraint("release IS NULL OR state = 'released'", name="erasure_obligations_release"),
        sa.CheckConstraint("follows IS DISTINCT FROM id", name="erasure_obligations_follows_another"),
        schema=SCHEMA,
    )
    # The listing's order, the earliest deadline first: a page is a keyset read.
    op.create_index("erasure_obligations_listing", _OBLIGATIONS, ["deadline", "id"], schema=SCHEMA)
    # The open obligations on a table, which a restore of its deleted branches and a branch delete ask about.
    op.create_index("erasure_obligations_open_on", _OBLIGATIONS, ["table_uuid"], postgresql_where=sa.text("state = 'open'"), schema=SCHEMA)
    # The obligations following one, which a verification walks down from it.
    op.create_index("erasure_obligations_following", _OBLIGATIONS, ["follows"], postgresql_where=sa.text("follows IS NOT NULL"), schema=SCHEMA)
    op.create_table(
        _RELEASES,
        sa.Column("obligation", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.{_OBLIGATIONS}.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("table_uuid", sa.Uuid, nullable=False),
        sa.Column("table_name", sa.Text(collation="C"), nullable=False),
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        sa.Column("requested_by", sa.Text, nullable=True),
        sa.Column("notified", ARRAY(sa.Text), nullable=False),
        # ``pinned_by``'s refs as the verification named them: tags, then branches deepest first.
        sa.Column("refs", ARRAY(sa.Text(collation="C")), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("phase", sa.Text, nullable=False, server_default=sa.text("'pending'")),
        # Recorded by the claiming tick before any delete: the tags it deletes and the branches it recreates, top-down.
        sa.Column("tags", ARRAY(sa.Text(collation="C")), nullable=False, server_default=sa.text("'{}'::text[]")),
        sa.Column("plan", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("last_error", sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column("claimed_by", sa.Text, nullable=True),
        sa.Column("claimed_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("phase IN ('pending', 'deleting', 'recreating')", name="erasure_releases_phase"),
        sa.CheckConstraint("table_name <> '' AND location <> ''", name="erasure_releases_named"),
        # A release exists only for what pins a residual.
        sa.CheckConstraint("cardinality(refs) > 0", name="erasure_releases_refs"),
        sa.CheckConstraint("jsonb_typeof(plan) = 'array'", name="erasure_releases_plan"),
        # A tick holds the release since one instant.
        sa.CheckConstraint("(claimed_by IS NULL) = (claimed_since IS NULL)", name="erasure_releases_claim"),
        schema=SCHEMA,
    )
    # What is due, earliest first; and the releases standing on a table, which a branch restore asks about.
    op.create_index("erasure_releases_due", _RELEASES, ["due_at", "obligation"], schema=SCHEMA)
    op.create_index("erasure_releases_of_table", _RELEASES, ["table_uuid"], schema=SCHEMA)
    # Least privilege, reviewed with the tables: the catalog's doors record, verify and list obligations, and its release
    # timer takes, advances and deletes a release. Maintenance holds none, so no pass can end an erasure or its release.
    grant("SELECT, INSERT, UPDATE", _OBLIGATIONS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _RELEASES, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
