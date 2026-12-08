"""A recorded grant names who wrote it: the catalog's converge, or the declaring identity at a door (ADR 0235).

``source`` is ``converge`` on a tuple the catalog wrote from the declaration it reads at boot and ``identity`` on one
the declaring identity granted at a grant door. Each takes back only its own: the converge revokes a ``converge`` row
its declaration dropped, and the identity's revoke removes an ``identity`` row and nothing else.

``source`` joins the key, so each writer keeps a record of its own for one tuple. A record is written before its
tuple and can outlive a write the store never answered; were the key the tuple alone, such a record of one writer
would swallow the other's record of the tuple it then writes, and that tuple would have no record its own writer
reads.

Every row written before this revision is the converge's, which the column's default says while it is added; the
default is then dropped, so every writer names its source. A constant default rewrites no row, and the key's index is
rebuilt over a table of one row per declared grant.

Revision ID: 0025
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Collation "C" as the key's other columns carry it (revision 0006): the key compares by code point.
    op.add_column("declared_grants", sa.Column("source", sa.Text(collation="C"), nullable=False, server_default="converge"), schema=SCHEMA)
    op.alter_column("declared_grants", "source", server_default=None, schema=SCHEMA)
    op.create_check_constraint("declared_grants_source", "declared_grants", "source IN ('converge', 'identity')", schema=SCHEMA)
    op.drop_constraint("declared_grants_pkey", "declared_grants", type_="primary", schema=SCHEMA)
    op.create_primary_key("declared_grants_pkey", "declared_grants", ["object", "relation", "grantee", "source"], schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
