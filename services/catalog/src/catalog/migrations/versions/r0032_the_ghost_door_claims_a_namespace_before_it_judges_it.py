"""The repair that ends a namespace missing from the index claims the namespace's row first, as `owed_step = 'judge'`.

The repair reads the index and the rows without a lock. Unclaimed, a namespace that another request drops or restores
meanwhile could read as gone while it stands.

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
