"""A governed table's or namespace's own row, keyed by its uuid, whose columns hold its deletion protection (ADR 0230 §1).

Revision ID: 0011
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "governed_objects",
        sa.Column("object_uuid", sa.Uuid, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("protected", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("protected_by", sa.Text, nullable=True),
        sa.CheckConstraint("kind IN ('table', 'namespace')", name="governed_objects_kind"),
        # An armed protection always names who armed it, and a cleared one names nobody.
        sa.CheckConstraint("protected = (protected_by IS NOT NULL)", name="governed_objects_armed_by"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog reads an object's protection at the doors that read it and at
    # every destructive door's guard, arms it (the first arming inserts the row), clears it, and deletes the row at the
    # object's ending; maintenance reads no protection.
    grant("SELECT, INSERT, UPDATE, DELETE", "governed_objects", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
