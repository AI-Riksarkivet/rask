"""A role says whether it is declared in git (`managed_by = 'git'`) or managed through the API (null).

It rewrites no row.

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
