"""An erasure release records when it was last attempted, so one that keeps failing goes behind the others that are due.

`NULL` is a release not attempted yet, as is every existing row.

Revision ID: 0041
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("erasure_releases", sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
