"""A table's history is held by rows: who may delete its versions, write its refs or work its hidden branches now (ADR
0230 §4, ADR 0176, [[LH-308]]).

One row a hold, under its table's row in ``rask.governed_objects``, so the table's ending deletes every hold with it and
a take after it is refused by the foreign key (`lakehouse.records.history_holds`). A take judges the table's live holds
behind a lock named by the table, so two takers that each insert a row of their own are ordered, and a hold lapses at
its expiry on the database's clock.

Both services take, renew and release holds: the catalog's doors and timers, and maintenance's reclaim (owner,
2026-12-13, D2). The grant reaches every table's holds, which adds no power over a table's history, since the hold is
cooperative and maintenance's vend could already reclaim without it; it adds the power to keep a table's ref writes out
for one hold.

DEPLOY IT INSIDE A READ-ONLY WINDOW (owner, 2026-12-13, D4). A pod of the previous image holds the fence on the control
root and one of this image holds a row, so during a rollout neither sees the other's hold: an old pod's tag create and a
new pod's or the new maintenance's reclaim could overlap, and the tag name a version the reclaim deletes (20 of 60 races
measured without a fence, ADR 0176). Two deploys from git: the running image with ``readOnlyWindow: true``, wait past
the request deadline and any pass in flight (``GET /management/v1/maintenance/due`` and the worker's log), then this
image with the window off. The window refuses every mutating door and holds the timers and maintenance's worker, so no
hold is taken on either side until every pod runs this image.

Rollout effect: none beyond the window. The fence records on the control root are discarded (ADR 0230 §13): each was a
lease of 15 minutes, and the window outlasts it. What an upgraded estate left under ``_history_fences/`` is read by
nothing.

Expand only: a new table no previous image reads, so it declares no floor.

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
        # The service whose session took the hold, read by an operator and judged by nothing.
        sa.Column("held_by", sa.Text, nullable=False, server_default=sa.text("current_setting('application_name')")),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("work IN ('reclaim', 'refs', 'branch', 'hidden')", name="history_holds_work"),
        sa.CheckConstraint("expires_at > taken_at", name="history_holds_expiry"),
        schema=SCHEMA,
    )
    # A take reads the table's holds, and the foreign key's cascade finds them by it.
    op.create_index("history_holds_of_table", _HOLDS, ["table_uuid"], schema=SCHEMA)
    # Least privilege, reviewed with the table: each service takes, renews and releases its own holds and deletes the
    # lapsed holds of a table it takes.
    grant("SELECT, INSERT, UPDATE, DELETE", _HOLDS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _HOLDS, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
