"""A cascade fences the namespace it drops before it lists what the namespace holds ([[LH-634]]).

A cascade drops what it listed, so an object created under the namespace after the listing would be left standing in
a namespace marked dropped. The fence is the cascade's mark on its namespace's row, written and committed before the
listing; a create reads it after its object is recorded, and undoes and refuses a create under a fenced namespace, so
every object either is listed or is refused. The fence names the request that raised it and when, and holds for a
request's lease: one whose request stopped is passed over once the lease has run.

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
