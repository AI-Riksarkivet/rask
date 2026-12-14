"""The files a commit added under its table's root are rows, and maintenance keeps no copy of them (ADR 0230 §4, [[LH-419]]).

One row a file a commit added, as the store held it when the catalog recorded it: its ETag and size, under its table's
row in ``rask.governed_objects``, so the table's ending deletes them (`lakehouse.records.committed_files`). The catalog
writes them before the version lands; maintenance's pass reads a table's rows in one query and deletes the rows of a
commit no retained version needs. Maintenance inserts none: a holder that could would record a replaced file as the one
committed.

Nothing is migrated (ADR 0230 §13, owner 2026-12-13): the records the control root kept are discarded, so a file
committed before the deploy is checked no more.

Expand only: a new table no previous image reads, so it declares no floor.

Revision ID: 0038
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

_FILES = "committed_files"


def upgrade() -> None:
    op.create_table(
        _FILES,
        sa.Column("table_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True),
        sa.Column("transaction_uuid", sa.Uuid, primary_key=True),
        # Relative to the table's root, a branch's under `tree/<branch>/`.
        sa.Column("path", sa.Text(collation="C"), primary_key=True),
        sa.Column("etag", sa.Text, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("size >= 0", name="committed_files_size"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog records a commit's files and forgets those of a commit that
    # never landed; maintenance reads them and forgets a commit's once no retained version needs them.
    grant("SELECT, INSERT, DELETE", _FILES, to="catalog")
    grant("SELECT, DELETE", _FILES, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
