"""A project or warehouse names the one attempt that is deleting it and when that attempt began.

Revision ID: 0014
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("projects", "warehouses"):
        op.add_column(table, sa.Column("deleting_attempt", sa.Text, nullable=True), schema=SCHEMA)
        op.add_column(table, sa.Column("deleting_since", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
        op.create_check_constraint(
            f"{table}_deleting_attempt",
            table,
            "(deleting_attempt IS NULL) = (deleting_since IS NULL) AND (deleting_attempt IS NULL OR deleting_by IS NOT NULL)",
            schema=SCHEMA,
        )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
