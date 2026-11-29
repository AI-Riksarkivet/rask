"""A project's standing roles: one row each, inserted when a role is made, deleted when it ends, never updated.

Revision ID: 0002
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.rows import ROLE_NAME_IN_PROJECT
from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "roles",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("project", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Text, nullable=False),
        sa.UniqueConstraint("project", "name", name=ROLE_NAME_IN_PROJECT),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog makes a role, reads it and ends it, and changes none, so it
    # holds no UPDATE; maintenance reads no role.
    grant("SELECT, INSERT, DELETE", "roles", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
