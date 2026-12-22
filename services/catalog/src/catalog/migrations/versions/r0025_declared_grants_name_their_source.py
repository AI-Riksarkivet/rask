"""A declared grant names who wrote it, and each writer revokes only its own.

`converge` is the catalog, from the declaration it reads at start, and `identity` is the declaring identity, through the
API. The source is part of the key, so that both can record one grant. Every existing row becomes `converge`.

It rewrites no row, and builds the primary key's index again.

Revision ID: 0025
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("declared_grants", sa.Column("source", sa.Text(collation="C"), nullable=False, server_default="converge"), schema=SCHEMA)
    op.alter_column("declared_grants", "source", server_default=None, schema=SCHEMA)
    op.create_check_constraint("declared_grants_source", "declared_grants", "source IN ('converge', 'identity')", schema=SCHEMA)
    op.drop_constraint("declared_grants_pkey", "declared_grants", type_="primary", schema=SCHEMA)
    op.create_primary_key("declared_grants_pkey", "declared_grants", ["object", "relation", "grantee", "source"], schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
