"""A project's or a warehouse's delete runs alone: its mark names the attempt that runs it, since when (ADR 0230 §1).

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
        # An attempt runs since one instant, and only a delete that has started runs one.
        op.create_check_constraint(
            f"{table}_deleting_attempt",
            table,
            "(deleting_attempt IS NULL) = (deleting_since IS NULL) AND (deleting_attempt IS NULL OR deleting_by IS NOT NULL)",
            schema=SCHEMA,
        )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
