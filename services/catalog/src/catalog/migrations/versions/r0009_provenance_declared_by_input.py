"""The inputs declared before a commit are kept for good, one row for each pair of tables.

This drops `provenance_declared` and creates it again, so every row it held is lost.

The catalog may not update or delete a row. A commit that failed cannot always be told from one that landed and was never
answered, and deleting the declaration of one that landed would let an erasure miss a derived table.

Revision ID: 0009
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("provenance_declared", schema=SCHEMA)
    op.create_table(
        "provenance_declared",
        sa.Column("out_table", sa.Uuid, primary_key=True),
        sa.Column("in_table", sa.Uuid, primary_key=True),
        # When the pair was first declared.
        sa.Column("declared_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    op.create_index("provenance_declared_by_input", "provenance_declared", ["in_table", "out_table"], schema=SCHEMA)
    grant("SELECT, INSERT", "provenance_declared", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
