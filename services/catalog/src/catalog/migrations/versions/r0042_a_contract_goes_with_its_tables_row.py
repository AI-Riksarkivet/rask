"""A table's data contract goes with the table's row, by a foreign key's cascade, and maintenance deletes no cadence stamp.

This deletes every contract whose table has no row in `rask.governed_objects`: nothing can reach it, and the key would
refuse it. Both tables are locked first, in the order a table's end writes them, so no such contract is committed between the
delete and the key. The previous image runs against the new schema, so there is no floor.

Revision ID: 0042
"""

from alembic import op

from catalog.core.schema import revoke
from lakehouse.database import SCHEMA


revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(f"LOCK TABLE {SCHEMA}.governed_objects, {SCHEMA}.contracts IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        f"DELETE FROM {SCHEMA}.contracts c WHERE NOT EXISTS (SELECT 1 FROM {SCHEMA}.governed_objects o WHERE o.object_uuid = c.table_uuid)"  # noqa: S608 — the schema's own name, a constant
    )
    op.create_foreign_key(
        "contracts_table_uuid_fkey",
        "contracts",
        "governed_objects",
        ["table_uuid"],
        ["object_uuid"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="CASCADE",
    )
    revoke("DELETE", "cadence_stamps", of="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
