"""An index of the tables each author committed to, for naming a table's writers to those who may read it.

Building the index blocks new provenance rows, for 0.09 s with 200,000 of them.

Revision ID: 0049
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("provenance_by_author", "provenance", ["author", "table_uuid"], schema=SCHEMA, postgresql_where=sa.text("author IS NOT NULL"))


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
