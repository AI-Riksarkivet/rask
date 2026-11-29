"""The estate's tenants: one row a project, one row a warehouse referencing its project and holding its bucket, and one
row a tuple the declaration converge wrote.

Revision ID: 0005
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA
from lakehouse.records.warehouse_records import WAREHOUSE_BUCKET, WAREHOUSE_PROJECT


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "projects",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Text, nullable=True),
        sa.Column("protected", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("protected_by", sa.Text, nullable=True),
        sa.Column("managed_by", sa.Text, nullable=True),
        sa.Column("deleting_by", sa.Text, nullable=True),
        sa.CheckConstraint("managed_by = 'git'", name="projects_managed_by"),
        sa.CheckConstraint("protected OR protected_by IS NULL", name="projects_protected_by"),
        schema=SCHEMA,
    )
    # The listing's key: it pages by creation time and then id.
    op.create_index("projects_listing", "projects", ["created_at", "id"], schema=SCHEMA)
    op.create_table(
        "warehouses",
        sa.Column("id", sa.Text, primary_key=True),
        # No ON DELETE: a project is not deleted while a warehouse names it, a row marked deleted included, whose bucket
        # still holds the project's bytes.
        sa.Column("project", sa.Text, sa.ForeignKey(f"{SCHEMA}.projects.id", name=WAREHOUSE_PROJECT), nullable=False),
        sa.Column("bucket", sa.Text, nullable=False),
        sa.Column("endpoint", sa.Text, nullable=True),
        sa.Column("delete_mode", sa.Text, nullable=True),
        sa.Column("trash_grace_days", sa.Double, nullable=True),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("protected", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("protected_by", sa.Text, nullable=True),
        sa.Column("managed_by", sa.Text, nullable=True),
        sa.Column("is_primary", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        # Who started the warehouse's delete, while it runs: no create acts on a warehouse whose delete is ending it.
        sa.Column("deleting_by", sa.Text, nullable=True),
        # A bucket is one warehouse's, a row marked deleted among them (ADR 0230 §1).
        sa.UniqueConstraint("bucket", name=WAREHOUSE_BUCKET),
        sa.CheckConstraint("delete_mode IN ('hard', 'soft')", name="warehouses_delete_mode"),
        sa.CheckConstraint("(delete_mode IS NOT DISTINCT FROM 'soft') = (trash_grace_days IS NOT NULL)", name="warehouses_delete_profile"),
        sa.CheckConstraint("trash_grace_days > 0 AND trash_grace_days <= 365", name="warehouses_trash_grace_days"),
        sa.CheckConstraint("status IN ('active', 'deactivated')", name="warehouses_status"),
        sa.CheckConstraint("managed_by = 'git'", name="warehouses_managed_by"),
        sa.CheckConstraint("protected OR protected_by IS NULL", name="warehouses_protected_by"),
        schema=SCHEMA,
    )
    op.create_index("warehouses_listing", "warehouses", ["created_at", "id"], schema=SCHEMA)
    # What a project's delete and its listing read: the warehouses naming the project.
    op.create_index("warehouses_by_project", "warehouses", ["project"], schema=SCHEMA)
    op.create_table(
        "declared_grants",
        sa.Column("object", sa.Text, primary_key=True),
        sa.Column("relation", sa.Text, primary_key=True),
        sa.Column("grantee", sa.Text, primary_key=True),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the tables: the catalog makes, changes and removes projects and warehouses through
    # their doors and the declaration converge, and records and forgets the tuples the converge wrote, which it never
    # changes; maintenance reads the projects and warehouses for its passes, its drift report and its tenancy rebuild,
    # and may change none (ADR 0230 §9).
    grant("SELECT, INSERT, UPDATE, DELETE", "projects", to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", "warehouses", to="catalog")
    grant("SELECT, INSERT, DELETE", "declared_grants", to="catalog")
    grant("SELECT", "projects", to="maintenance")
    grant("SELECT", "warehouses", to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
