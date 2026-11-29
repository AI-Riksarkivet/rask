"""Every key and ordering column of the catalog's records compares by code point (collation "C"), whatever the
database's own collation.

The catalog pages a listing by a key and orders names as Python does, by code point. A database created with a
language's collation (the development fixture's `en_US.utf8`, a platform cluster's default) orders `a-ac` after `aab`,
which made a paged root listing skip a warehouse (the Postgres foundation review's F1, measured 2026-11-29). Declared on
the columns, the order travels with the schema and each column's index still serves it; equality is unchanged, since
every collation involved is deterministic.

Revision ID: 0006
"""

from typing import Final

from alembic import op

from lakehouse.database import SCHEMA


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

#: Each table's text columns that key it, reference another table's key, or order a listing.
_KEYS: Final = frozendict(
    principals=("principal",),
    roles=("project", "name"),
    maintenance_policies=("kind", "key"),
    projects=("id",),
    warehouses=("id", "project", "bucket"),
    declared_grants=("object", "relation", "grantee"),
)


def upgrade() -> None:
    for table, columns in _KEYS.items():
        altered = ", ".join(f'ALTER COLUMN "{column}" TYPE text COLLATE "C"' for column in columns)
        op.execute(f'ALTER TABLE {SCHEMA}."{table}" {altered}')


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
