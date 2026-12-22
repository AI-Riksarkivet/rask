"""An index on a table's commits by when they were recorded, for `catalog.services.provenance.recorded_since`.

The primary key does not order by time, so without it the query reads every commit of the table. Building it blocks
writes to `provenance`.

Revision ID: 0010
"""

from alembic import op

from lakehouse.database import SCHEMA


revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "provenance_by_table_recorded", "provenance", ["table_uuid", "recorded_at"], schema=SCHEMA, postgresql_include=["ref", "incarnation", "version"]
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
