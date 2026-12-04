"""The bases the catalog sanctioned for the table at a location are rows (ADR 0230 §1).

A manifest's base list is a writer's claim, and these rows are the catalog's word instead: written by its create and
register doors, read by every door that vends a table or serves its rows, and by maintenance. A record is keyed by the
location, not by the table's row, because a deregister ends the row and leaves the bytes in place with their record: a
clone registered there again reads the version it pins from the record once its own first transaction has expired. A
table with no foreign base still has a record, which is what says the record was first written. Nothing is migrated (ADR
0230 §13): the records the control root kept are not read again.

Revision ID: 0016
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_RECORDS = "base_records"
_ENTRIES = "base_entries"


def upgrade() -> None:
    op.create_table(
        _RECORDS,
        # Decoded, with no trailing slash, as a table's ``claimed_path``, and compared by code point like every path here.
        sa.Column("location", sa.Text(collation="C"), primary_key=True),
        sa.CheckConstraint("location <> '' AND right(location, 1) <> '/'", name="base_records_location"),
        schema=SCHEMA,
    )
    op.create_table(
        _ENTRIES,
        sa.Column("location", sa.Text(collation="C"), sa.ForeignKey(f"{SCHEMA}.{_RECORDS}.location", ondelete="CASCADE"), primary_key=True),
        # Normalised (no scheme, no edge slashes) as spelled.
        sa.Column("path", sa.Text(collation="C"), primary_key=True),
        sa.Column("store", sa.Text(collation="C"), primary_key=True),
        sa.Column("is_dataset_root", sa.Boolean, primary_key=True),
        sa.Column("role", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=True),
        sa.Column("origin", sa.Text, nullable=False),
        sa.Column("source_table", sa.Text(collation="C"), nullable=True),
        sa.Column("tag", sa.Text, nullable=True),
        sa.Column("version", sa.BigInteger, nullable=True),
        sa.Column("branch", sa.Text, nullable=True),
        sa.CheckConstraint("path <> '' AND left(path, 1) <> '/' AND right(path, 1) <> '/'", name="base_entries_path"),
        sa.CheckConstraint("store <> ''", name="base_entries_store"),
        sa.CheckConstraint("role IN ('external_blob', 'data', 'derived_from')", name="base_entries_role"),
        sa.CheckConstraint("origin IN ('create', 'register')", name="base_entries_origin"),
        # Only a clone's entry names the table it reads through and the version it pins there.
        sa.CheckConstraint(
            "role = 'derived_from' OR (source_table IS NULL AND tag IS NULL AND version IS NULL AND branch IS NULL)", name="base_entries_derived"
        ),
        sa.CheckConstraint("version IS NULL OR version >= 0", name="base_entries_version"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the tables: the catalog's create and register doors write a record and its entries, a
    # failed write's undo deletes what it added, a clone registered again re-pins its entry, and a table's ending deletes
    # the record once the tags it names are released; maintenance reads them for its audit, its pass and its purge.
    grant("SELECT, INSERT, DELETE", _RECORDS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _ENTRIES, to="catalog")
    for table in (_RECORDS, _ENTRIES):
        grant("SELECT", table, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
