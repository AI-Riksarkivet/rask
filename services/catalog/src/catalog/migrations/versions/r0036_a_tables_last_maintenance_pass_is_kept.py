"""How the last maintenance pass of each table ended.

It holds the class of an error and never its message, which could show a storage location to anyone who may describe the
table.

Revision ID: 0036
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

_OUTCOMES = "maintenance_outcomes"


def upgrade() -> None:
    op.create_table(
        _OUTCOMES,
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ok", sa.Boolean, nullable=False),
        sa.Column("failed_at", sa.Text, nullable=True),
        sa.Column("error_class", sa.Text, nullable=True),
        sa.Column("consecutive_failures", sa.Integer, nullable=False),
        sa.CheckConstraint("failed_at IN ('open', 'refs', 'maintain', 'auto_cleanup', 'committed files', 'pass')", name="maintenance_outcomes_step"),
        sa.CheckConstraint(
            "(ok AND failed_at IS NULL AND error_class IS NULL AND consecutive_failures = 0)"
            " OR (NOT ok AND failed_at IS NOT NULL AND error_class IS NOT NULL AND consecutive_failures >= 1)",
            name="maintenance_outcomes_failure",
        ),
        sa.CheckConstraint("length(error_class) <= 128", name="maintenance_outcomes_class"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE", _OUTCOMES, to="maintenance")
    grant("SELECT", _OUTCOMES, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
