"""A table's last maintenance pass records why it left one of the table's datasets alone; `NULL` when it left none.

No check ties the reason to `ok`: the previous image writes a failed pass without this column, which leaves an older
reason beside the failure.

Revision ID: 0043
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None

_OUTCOMES = "maintenance_outcomes"
_REASONS = (
    "manifest_flags",
    "invalid_ref",
    "nested_branch",
    "governed_elsewhere",
    "unauthenticated",
    "vending_not_direct",
    "unnamed",
    "unidentified",
    "vend_denied",
    "table_not_governed",
    "policy_interval",
    "history_fenced",
    "policy_changed",
)


def upgrade() -> None:
    op.add_column(_OUTCOMES, sa.Column("declined_by", sa.Text, nullable=True), schema=SCHEMA)
    op.create_check_constraint("maintenance_outcomes_declined", _OUTCOMES, sa.column("declined_by").in_(_REASONS), schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
