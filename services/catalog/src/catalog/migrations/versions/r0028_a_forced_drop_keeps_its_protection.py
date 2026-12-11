"""A forced drop keeps the protection it overrode, so an undrop restores the object protected ([[LH-634]]).

``force=true`` turns a protection's lock for one drop and nothing else: the protection is its owner's decision about the
object, which the trash keeps for an undrop as it keeps the object's labels and policy. A trashed row may therefore be
protected, and the check that refused one goes. Every protection a drop reads is a live row's
(``dropped_at IS NULL AND protected``), so a protected row in the trash guards nothing until its undrop makes it live.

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
