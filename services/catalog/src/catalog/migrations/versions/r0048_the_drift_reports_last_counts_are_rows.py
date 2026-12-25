"""The last count of each category of maintenance's drift report. The catalog reads none of it.

Revision ID: 0048
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

_COUNTS = "drift_counts"


def upgrade() -> None:
    op.create_table(
        _COUNTS,
        sa.Column("category", sa.Text(collation="C"), primary_key=True),
        sa.Column("items", sa.Integer, nullable=False),
        sa.CheckConstraint("items >= 0", name="drift_counts_items"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE", _COUNTS, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
