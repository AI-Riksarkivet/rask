"""The ghost door claims a namespace's row before it reads whether the namespace stands (``owed_step = 'judge'``).

The drift repair's door ends a namespace no index records and no create is still writing. Its readings of the indexes and
of the rows are unlocked, so a door moving the namespace between them could make a standing namespace read as gone. The
door therefore owes a step on the namespace's row first, as a table's doors do on theirs: while it is owed, a drop's mark
lands on no row (``catalog.services.trashing.mark_dropped``) and an undrop claims none, since a claimed row is live. The
step is owed on a live row only, which the existing ``governed_objects_owed_dropped`` constraint already holds it to, so
only the list of steps changes. A claim on a row the door inserted carries ``owed_detail`` ``{"inserted": true}``, so its
withdrawal deletes the row it wrote and leaves one that stood as it was.

Revision ID: 0032
"""

from alembic import op

from lakehouse.database import SCHEMA


revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

_TABLE = "governed_objects"


def upgrade() -> None:
    op.drop_constraint("governed_objects_owed_step", _TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(
        "governed_objects_owed_step",
        _TABLE,
        "owed_step IN ('create', 'register', 'rename', 'deregister', 'drop', 'undrop', 'release', 'judge')",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
