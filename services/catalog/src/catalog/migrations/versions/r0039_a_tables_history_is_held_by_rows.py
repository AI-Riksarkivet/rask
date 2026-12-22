"""Who holds a table's history now, so that versions are not deleted while a tag or branch is written.

Deploy it inside a read-only window. The previous image keeps its holds on the object store and this one keeps them here,
so neither sees the other's, and a tag could name a version that is being deleted.

1. Deploy the running image with `readOnlyWindow: true`.
2. Wait out the request deadline and every maintenance pass in flight, which `GET /management/v1/maintenance/due` and the
   worker's log show.
3. Deploy this image with the window off.

The old holds are not copied: each lapses within 15 minutes. Nothing reads what is left under `_history_fences/`.

Revision ID: 0039
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

_HOLDS = "history_holds"


def upgrade() -> None:
    op.create_table(
        _HOLDS,
        sa.Column("token", sa.Uuid, primary_key=True),
        sa.Column("table_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False),
        sa.Column("work", sa.Text(collation="C"), nullable=False),
        # The service that took the hold, for an operator to read.
        sa.Column("held_by", sa.Text, nullable=False, server_default=sa.text("current_setting('application_name')")),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("work IN ('reclaim', 'refs', 'branch', 'hidden')", name="history_holds_work"),
        sa.CheckConstraint("expires_at > taken_at", name="history_holds_expiry"),
        schema=SCHEMA,
    )
    op.create_index("history_holds_of_table", _HOLDS, ["table_uuid"], schema=SCHEMA)
    grant("SELECT, INSERT, UPDATE, DELETE", _HOLDS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _HOLDS, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
