"""The schema records its floor: the newest revision of the oldest image that can still run against it.

A revision that an older image cannot run against sets the module constant `serves_from`, and the migration records it.
Any other revision sets none and leaves the floor as it is. An older image starts only when it knows the floor's revision.

The floor starts at 0032, because an image that ends at 0031 cannot read the `judge` step that 0032 added.

Revision ID: 0033
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

serves_from = "0032"

_FLOOR = "schema_floor"


def upgrade() -> None:
    op.create_table(
        _FLOOR,
        # A key that is always true, so the table can hold only one row.
        sa.Column("singleton", sa.Boolean, primary_key=True, server_default=sa.true()),
        sa.Column("serves_from", sa.Text(collation="C"), nullable=False),
        sa.CheckConstraint("singleton", name="schema_floor_one_row"),
        sa.CheckConstraint("serves_from <> ''", name="schema_floor_named"),
        schema=SCHEMA,
    )
    grant("SELECT", _FLOOR, to="catalog")
    grant("SELECT", _FLOOR, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
