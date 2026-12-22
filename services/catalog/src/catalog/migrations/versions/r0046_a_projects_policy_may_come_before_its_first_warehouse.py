"""A project's maintenance policy may name no bucket, so it is in force before the project's first warehouse and table.

An image at revision 0045 refuses to read a project's policy that names no bucket: its maintenance decides nothing for the
project's tables, and the listing of the project's policies fails. That can happen only while such an image's pods still
serve, or after a rollback to it.

Revision ID: 0046
"""

from alembic import op

from lakehouse.database import SCHEMA


revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None

_TABLE = "maintenance_policies"


def upgrade() -> None:
    op.drop_constraint("maintenance_policies_buckets", _TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint("maintenance_policies_buckets", _TABLE, "kind = 'project' OR cardinality(buckets) = 0", schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
