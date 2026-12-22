"""A declared grant says whether its writer made the grant (`written`) or found it already there.

Revoking one that was only found deletes the record and leaves the grant, which somebody else made. Existing rows
read as `written` through a constant default, which rewrites no row.

Revision ID: 0027
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("declared_grants", sa.Column("written", sa.Boolean(), nullable=False, server_default=sa.true()), schema=SCHEMA)
    op.alter_column("declared_grants", "written", server_default=None, schema=SCHEMA)
    grant("UPDATE (written)", "declared_grants", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
