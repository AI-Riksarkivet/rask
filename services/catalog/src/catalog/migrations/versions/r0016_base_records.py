"""The storage bases the catalog allows the table at a location to read from. A manifest's own list is only its writer's claim.

A record is keyed by location, because it must outlive a deregister: the bytes stay, and a clone registered there again
reads from it the version it pins. A table with no other base has a record with no entries. Records kept on the object
store before this revision are not copied.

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
        # Spelled as `governed_objects.claimed_path`: decoded, with no trailing slash.
        sa.Column("location", sa.Text(collation="C"), primary_key=True),
        sa.CheckConstraint("location <> '' AND right(location, 1) <> '/'", name="base_records_location"),
        schema=SCHEMA,
    )
    op.create_table(
        _ENTRIES,
        sa.Column("location", sa.Text(collation="C"), sa.ForeignKey(f"{SCHEMA}.{_RECORDS}.location", ondelete="CASCADE"), primary_key=True),
        # With no scheme and no slash at either end, and not decoded.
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
        # Only a clone's entry names a source table and the version it pins there.
        sa.CheckConstraint(
            "role = 'derived_from' OR (source_table IS NULL AND tag IS NULL AND version IS NULL AND branch IS NULL)", name="base_entries_derived"
        ),
        sa.CheckConstraint("version IS NULL OR version >= 0", name="base_entries_version"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, DELETE", _RECORDS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _ENTRIES, to="catalog")
    for table in (_RECORDS, _ENTRIES):
        grant("SELECT", table, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
