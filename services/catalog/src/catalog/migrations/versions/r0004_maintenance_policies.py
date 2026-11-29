"""Maintenance policies: one row a table's, namespace's or project's policy, keyed by its kind and its key, its settings
as the catalog's door validated them.

Revision ID: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "maintenance_policies",
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("buckets", ARRAY(sa.Text), nullable=False, server_default="{}"),
        sa.Column("settings", JSONB, nullable=False),
        sa.Column("set_by", sa.Text, nullable=True),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('table', 'namespace', 'project')", name="maintenance_policies_kind"),
        # A project's policy is matched by its buckets and nothing else is: a table's or namespace's names none.
        sa.CheckConstraint("(kind = 'project') = (cardinality(buckets) > 0)", name="maintenance_policies_buckets"),
        sa.CheckConstraint("jsonb_typeof(settings) = 'object'", name="maintenance_policies_settings_object"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog sets, reads and deletes a policy; maintenance reads the one
    # that governs a table and may change none (ADR 0230 §9).
    grant("SELECT, INSERT, UPDATE, DELETE", "maintenance_policies", to="catalog")
    grant("SELECT", "maintenance_policies", to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
