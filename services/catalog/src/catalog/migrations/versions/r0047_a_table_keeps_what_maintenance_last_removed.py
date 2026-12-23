"""A table's maintenance outcome keeps what the last pass that removed anything removed; `NULL` where none has.

Revision ID: 0047
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None

_OUTCOMES = "maintenance_outcomes"


def upgrade() -> None:
    op.add_column(_OUTCOMES, sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.add_column(_OUTCOMES, sa.Column("removed_versions", sa.Integer, nullable=True), schema=SCHEMA)
    op.add_column(_OUTCOMES, sa.Column("removed_bytes", sa.BigInteger, nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        "maintenance_outcomes_removal",
        _OUTCOMES,
        "num_nulls(removed_at, removed_versions, removed_bytes) IN (0, 3) AND removed_versions >= 0 AND removed_bytes >= 0",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
