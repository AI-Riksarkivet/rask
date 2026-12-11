"""A recorded grant says whether its writer wrote the tuple, or found it standing (ADR 0235 §8).

The declaring identity records every rung it asks for, so the declared-grants read lists each one git declares and the
identity does not ask for it again. A rung it found already held was granted at a door, and deleting the resource that
declares it must not revoke it: ``written`` is ``false`` on such a record, and the identity's revoke of it drops the
record and leaves the tuple. A record it wrote the tuple for is ``true``, and its revoke takes the tuple back.

Every row written before this revision records a tuple its writer wrote (the converge and the identity recorded only
those), which the column's default says while it is added; the default is then dropped, so every writer says which it
is. A constant default rewrites no row.

The catalog may update ``written`` alone: a grant that writes a tuple it had found marks the record written in the
insert that would otherwise make it (``ON CONFLICT DO UPDATE``), which needs the column's ``UPDATE`` privilege.

Revision ID: 0027
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("declared_grants", sa.Column("written", sa.Boolean(), nullable=False, server_default=sa.true()), schema=SCHEMA)
    op.alter_column("declared_grants", "written", server_default=None, schema=SCHEMA)
    grant("UPDATE (written)", "declared_grants", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
