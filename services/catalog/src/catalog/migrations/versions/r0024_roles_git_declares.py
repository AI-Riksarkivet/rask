"""A role records who owns its declaration, as a project and a warehouse do (ADR 0235).

``managed_by`` is ``git`` on a role the estate's declaration holds and null on one its project's role doors manage. The
catalog marks and releases a role, and gives an adopted one the description its declaration names, so it may update
those two columns and no other: a role's project, name and maker stay as they were written.

The column is nullable with no default, so adding it rewrites no row, and the check is validated against a table of one
row per role.

Revision ID: 0024
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("roles", sa.Column("managed_by", sa.Text, nullable=True), schema=SCHEMA)
    op.create_check_constraint("roles_managed_by", "roles", "managed_by = 'git'", schema=SCHEMA)
    grant("UPDATE (managed_by, description)", "roles", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
