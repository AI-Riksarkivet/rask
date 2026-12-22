"""An object in the trash may keep its protection, so that restoring it after a forced drop brings the protection back.

Revision ID: 0028
"""

from alembic import op

from lakehouse.database import SCHEMA


revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("governed_objects_dropped_unprotected", "governed_objects", type_="check", schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
