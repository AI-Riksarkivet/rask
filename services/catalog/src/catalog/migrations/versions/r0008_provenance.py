"""Provenance as the catalog's own rows (ADR 0231): each announced commit with its run and inputs, the links a walk reads,
the inputs a door declared before a commit that is not settled yet, and where each table named in them was last seen.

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
        # '' is main; a branch is its name, and its incarnation tells a branch created again under the name apart, since
        # a recreated branch numbers its versions again.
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
        # Nothing queries inside them: a walk reads the links, and a commit is read whole by its key.
        sa.Column("inputs", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("ref <> '' OR incarnation = ''", name="provenance_main_has_no_incarnation"),
        sa.CheckConstraint("version >= 0", name="provenance_version"),
        sa.CheckConstraint("(run_id IS NULL) = (job_namespace IS NULL) AND (run_id IS NULL) = (job IS NULL)", name="provenance_run"),
        sa.CheckConstraint("jsonb_typeof(inputs) = 'array' AND jsonb_array_length(inputs) <= 64", name="provenance_inputs"),
        schema=SCHEMA,
    )
    # Written once and never changed: the catalog's role inserts a commit and reads it, and holds nothing more on it.
    grant("SELECT, INSERT", "provenance", to="catalog")


def _links() -> None:
    op.create_table(
        "provenance_links",
        sa.Column("out_table", sa.Uuid, primary_key=True),
        sa.Column("in_table", sa.Uuid, primary_key=True),
        sa.Column("first_declared_at", sa.DateTime(timezone=True), nullable=False),
        # The newest commit that declared the link, which keys its row of `provenance`; none for a clone's link, which no
        # version commit declares.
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
    # A downstream walk reads the links by their input; an upstream one by their output, which the key leads with.
    op.create_index("provenance_links_by_input", "provenance_links", ["in_table", "out_table"], schema=SCHEMA)
    # A link is a fact about history once a commit confirmed it, so none is ever deleted.
    grant("SELECT, INSERT, UPDATE", "provenance_links", to="catalog")


def _declared() -> None:
    op.create_table(
        "provenance_declared",
        # One filing a commit, shared by its attempts, so an attempt that declares again writes nothing new.
        sa.Column("filing", sa.Uuid, primary_key=True),
        sa.Column("in_table", sa.Uuid, primary_key=True),
        sa.Column("out_table", sa.Uuid, nullable=False),
        sa.Column("declared_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    # A commit's confirmation and the reconcile's drop read a table's declarations by its output.
    op.create_index("provenance_declared_by_output", "provenance_declared", ["out_table", "in_table"], schema=SCHEMA)
    grant("SELECT, INSERT, DELETE", "provenance_declared", to="catalog")


def _tables() -> None:
    op.create_table(
        "provenance_tables",
        sa.Column("table_uuid", sa.Uuid, primary_key=True),
        # The location's claim names the table's current name while it records the uuid; a rename never moves a location.
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE", "provenance_tables", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
