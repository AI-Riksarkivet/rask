"""An index of the tables that are not in the trash, by name, for the table search and a warehouse's table count.

`owed_step` is included so that both queries read the index alone. A trigram index would find a rare substring faster,
but needs the `pg_trgm` extension, which not every Postgres offers. Building the index blocks writes to
`governed_objects`, for 0.08 s with 200,000 tables.

Revision ID: 0034
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

_TABLE = "governed_objects"


def upgrade() -> None:
    op.create_index(
        "governed_objects_standing_tables_by_name",
        _TABLE,
        ["name", "object_uuid"],
        schema=SCHEMA,
        postgresql_include=["owed_step"],
        postgresql_where=sa.text("kind = 'table' AND dropped_at IS NULL"),
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
