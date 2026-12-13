"""A standing table is found by its name: a partial index of the table rows that stand, in the order of their names.

The table search (``GET /management/v1/tables``) pages the tables it finds in the order of their names and uuids, and a
warehouse's statistics count the tables beneath a name, which by code point (``COLLATE "C"``) is one range of names. Both
read this index alone: its predicate is every table row not in the trash, and it carries ``owed_step`` so the step a row
owes is judged from the index, never the heap. Measured on Postgres 19.0 with 200,000 table rows: a page of a text most
names hold reads 54 buffers (0.1 ms) where the table's scan read 3,603 (31 ms); a text 20 names hold reads the index
alone, 1,656 buffers (24 ms) against the scan's 3,603 (17 ms on three workers); a warehouse's 10,000 tables are counted
from 439 buffers (3 ms) against 3,513 (16 ms). It builds in 0.08 s and holds 13 MB there.

A trigram index (``pg_trgm``) would find a rarely held text without walking the index, at the cost of an extension the
platform's Postgres must offer and the database's owner must create, and of a GIN entry on every table's create and
rename. A substring read bounded by the index's size is not worth that requirement on the platform.

Expand only: no column, key or value a previous image reads changes, so it declares no floor.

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
