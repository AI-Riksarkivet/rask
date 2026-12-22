"""A cascading drop marks its namespace before it lists what the namespace holds.

A create under a marked namespace is refused and undone. Without the mark, an object created after the listing would be
left in a dropped namespace. A mark whose request stopped lapses with that request's lease.

Revision ID: 0029
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("governed_objects", sa.Column("cascade_fence", sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column("governed_objects", sa.Column("cascade_fenced_at", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        "governed_objects_cascade_fence_whole",
        "governed_objects",
        "(cascade_fence IS NULL) = (cascade_fenced_at IS NULL) AND (cascade_fence IS NULL OR kind = 'namespace')",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
