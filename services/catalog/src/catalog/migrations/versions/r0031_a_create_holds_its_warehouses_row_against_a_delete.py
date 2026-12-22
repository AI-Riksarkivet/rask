"""A create of a warehouse that already has a row holds that row while it touches the store, and no delete starts meanwhile.

A delete in that time could free the bucket for another project's warehouse, whose mark on the bucket the create would
then overwrite. The hold is kept apart from the claim of revision 0030, because a lapsed claim is withdrawn by deleting
its row.

Revision ID: 0031
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("warehouses", sa.Column("held_by", sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column("warehouses", sa.Column("held_since", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        "warehouses_held",
        "warehouses",
        "(held_by IS NULL) = (held_since IS NULL) AND (held_by IS NULL OR (deleting_by IS NULL AND claim_attempt IS NULL))",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
