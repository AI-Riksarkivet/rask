"""Provenance: each announced commit, the links between tables, the inputs declared before a commit, and the tables named.

Revision ID: 0008
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _commits()
    _links()
    _declared()
    _tables()


def _commits() -> None:
    op.create_table(
        "provenance",
        sa.Column("table_uuid", sa.Uuid, primary_key=True),
        # '' is main. The incarnation tells a branch from an earlier one of the same name, whose version numbers it repeats.
        sa.Column("ref", sa.Text(collation="C"), primary_key=True),
        sa.Column("incarnation", sa.Text(collation="C"), primary_key=True),
        sa.Column("version", sa.BigInteger, primary_key=True),
        sa.Column("operation", sa.Text, nullable=False),
        sa.Column("author", sa.Text, nullable=True),
        sa.Column("run_id", sa.Uuid, nullable=True),
        sa.Column("job_namespace", sa.Text, nullable=True),
        sa.Column("job", sa.Text, nullable=True),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_id", sa.Text(collation="C"), nullable=True),
        sa.Column("inputs", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("ref <> '' OR incarnation = ''", name="provenance_main_has_no_incarnation"),
        sa.CheckConstraint("version >= 0", name="provenance_version"),
        sa.CheckConstraint("(run_id IS NULL) = (job_namespace IS NULL) AND (run_id IS NULL) = (job IS NULL)", name="provenance_run"),
        sa.CheckConstraint("jsonb_typeof(inputs) = 'array' AND jsonb_array_length(inputs) <= 64", name="provenance_inputs"),
        schema=SCHEMA,
    )
    # No UPDATE or DELETE: the record of a commit never changes.
    grant("SELECT, INSERT", "provenance", to="catalog")


def _links() -> None:
    op.create_table(
        "provenance_links",
        sa.Column("out_table", sa.Uuid, primary_key=True),
        sa.Column("in_table", sa.Uuid, primary_key=True),
        sa.Column("first_declared_at", sa.DateTime(timezone=True), nullable=False),
        # The newest commit that declared the link. Null for a clone's link, which no commit declares.
        sa.Column("last_ref", sa.Text(collation="C"), nullable=True),
        sa.Column("last_incarnation", sa.Text(collation="C"), nullable=True),
        sa.Column("last_version", sa.BigInteger, nullable=True),
        sa.Column("last_committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(last_ref IS NULL) = (last_incarnation IS NULL) AND (last_ref IS NULL) = (last_version IS NULL) "
            "AND (last_ref IS NULL) = (last_committed_at IS NULL)",
            name="provenance_links_last_commit",
        ),
        schema=SCHEMA,
    )
    op.create_index("provenance_links_by_input", "provenance_links", ["in_table", "out_table"], schema=SCHEMA)
    # No DELETE: an erasure follows the links, and one removed would hide a derived table from it.
    grant("SELECT, INSERT, UPDATE", "provenance_links", to="catalog")


def _declared() -> None:
    op.create_table(
        "provenance_declared",
        # One per commit, shared by its retries.
        sa.Column("filing", sa.Uuid, primary_key=True),
        sa.Column("in_table", sa.Uuid, primary_key=True),
        sa.Column("out_table", sa.Uuid, nullable=False),
        sa.Column("declared_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    op.create_index("provenance_declared_by_output", "provenance_declared", ["out_table", "in_table"], schema=SCHEMA)
    grant("SELECT, INSERT, DELETE", "provenance_declared", to="catalog")


def _tables() -> None:
    op.create_table(
        "provenance_tables",
        sa.Column("table_uuid", sa.Uuid, primary_key=True),
        # A rename never moves a table's location, so the current name can be found by it.
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE", "provenance_tables", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
