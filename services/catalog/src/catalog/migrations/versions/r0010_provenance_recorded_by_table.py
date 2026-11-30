"""A table's recorded commits are read by the time they were recorded (ADR 0231): the commit reconcile's one query a table.

`catalog.services.provenance.recorded_since` reads every ``(ref, incarnation, version)`` of one table recorded since a
time, once a pass for every table a door filed a commit for. The key leads with the table but orders its rows by ref,
incarnation and version, so the time bounds nothing there: measured on 100,000 versions of one table, that read went
through all 100,000 rows to answer 6,525. This index orders a table's rows by when they were recorded and carries the
three columns the read answers, so the window is one range of the index and the heap is not read for its columns.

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
