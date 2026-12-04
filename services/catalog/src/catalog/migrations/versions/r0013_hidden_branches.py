"""The branches a recoverable delete keeps hidden, one row each under its table's own row (ADR 0230 §1, [[LH-619]]).

Revision ID: 0013
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_TABLE = "hidden_branches"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        # A child of its table's row, so the table's ending deletes it in the statement that deletes that row.
        sa.Column("table_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False),
        # Compared by code point, as Lance compares a branch name.
        sa.Column("name", sa.Text(collation="C"), nullable=False),
        sa.Column("location", sa.Text, nullable=False),
        sa.Column("reference", sa.Text, nullable=False),
        sa.Column("parent_branch", sa.Text, nullable=True),
        sa.Column("parent_version", sa.BigInteger, nullable=False),
        sa.Column("identifier", sa.Text, nullable=True),
        sa.Column("tag", sa.Text, nullable=False),
        sa.Column("dropped_by", sa.Text, nullable=False),
        sa.Column("dropped_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owed_step", sa.Text, nullable=True),
        sa.Column("owed_by", sa.Text, nullable=True),
        sa.Column("owed_since", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("table_uuid", "name", name="hidden_branches_pkey"),
        sa.CheckConstraint("parent_version >= 0", name="hidden_branches_parent_version"),
        sa.CheckConstraint("dropped_at <= deadline", name="hidden_branches_deadline"),
        sa.CheckConstraint("owed_step IN ('hide', 'restore', 'purge')", name="hidden_branches_owed_step"),
        # A step is owed by one request, since one instant.
        sa.CheckConstraint("(owed_step IS NULL) = (owed_by IS NULL) AND (owed_step IS NULL) = (owed_since IS NULL)", name="hidden_branches_owed_by"),
        schema=SCHEMA,
    )
    # The deadline's timer finds the hidden branches past their deadline; its filter is this predicate.
    op.create_index("hidden_branches_due", _TABLE, ["deadline"], schema=SCHEMA, postgresql_where=sa.text("owed_step IS NULL"))
    # The same timer settles a step a request left owed.
    op.create_index("hidden_branches_owed", _TABLE, ["owed_since"], schema=SCHEMA, postgresql_where=sa.text("owed_step IS NOT NULL"))
    # Least privilege, reviewed with the table: the catalog hides, restores and purges a branch, each at its own door or
    # timer; maintenance never reads one, since the tag each holds is what keeps its versions from a cleanup.
    grant("SELECT, INSERT, UPDATE, DELETE", _TABLE, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
