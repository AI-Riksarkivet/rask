"""The inputs a door declared, one row a pair of tables and kept for good (ADR 0231): the before-the-commit record an
erasure's walk reads by input.

A declared input is never updated or deleted: no door, commit or reconcile pass can tell every commit that failed from
one that landed with its answer lost, and a declaration deleted for a commit that landed releases an erasure wrongly. So
the table is keyed by the pair, written once, and the catalog's role holds `SELECT, INSERT` on it and nothing more.
Revision 0008 made it one row a commit attempt, with a grant to delete; the estate is pre-production and its declared
rows are test data, so the table is dropped and made again in this shape.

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
        # The pair's first declaration: a new link takes its first declaration from it.
        sa.Column("declared_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    # `catalog.services.provenance.derived_to_the_last` reads, level by level, the tables declared written from the
    # frontier, so the output rides in the index and a level is answered from it alone; the key, led by the output,
    # serves a commit's link and the late-derived watch.
    op.create_index("provenance_declared_by_input", "provenance_declared", ["in_table", "out_table"], schema=SCHEMA)
    grant("SELECT, INSERT", "provenance_declared", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
