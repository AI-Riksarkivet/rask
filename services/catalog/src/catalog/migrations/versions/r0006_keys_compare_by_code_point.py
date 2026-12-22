"""Every key and ordering column compares by code point (collation `C`), whatever the database's own collation.

The catalog pages listings in the order Python gives names, by code point. Under a language's collation such as
`en_US.utf8` the order differs, and a paged listing skips rows. Give every later text key column the same collation.

The change of type locks each table against reads and writes while it runs, and rebuilds the indexes on the columns.

Revision ID: 0006
"""

from typing import Final

from alembic import op

from lakehouse.database import SCHEMA


revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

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
