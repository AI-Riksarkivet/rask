"""A ref's commit turn is a row: which commit finalizes next on a table's ref once a commit lost its race (ADR 0230 §4,
ADR 0186, [[LH-259]]).

One row per ``(table, ref)``, under its table's row in ``rask.governed_objects``, so the table's ending deletes its turns
with it. A take is one conditional upsert that overwrites only a turn lapsed on the database's clock, so the database
picks the winner of two takers (`catalog.services.commit_turns`); a turn that is never released lapses at its expiry and
the next take overwrites it, so no sweep is needed. Only the catalog takes, hands, reads and releases turns; maintenance
holds no grant.

DEPLOY IT INSIDE A READ-ONLY WINDOW (owner, 2026-12-14). A pod of the previous image keeps its turns on the control root
and a pod of this image keeps them as rows, so during a rollout neither sees the other's, and two commit turns for one
table's ref would be granted at once, one on each side. Three deploys from git: the running image with
``readOnlyWindow: true``, waiting past the request deadline so no commit holding a turn is still in flight; this image
with the window still on; then the window off. The window refuses every mutating door, so no turn is taken on either
side until every pod runs this image.

Rollout effect: none beyond the window. Each turn on the store is a lease of 30 seconds and is discarded, not migrated
(ADR 0230 §13): the window outlasts it. What an upgraded estate left under ``_commit_turns/`` is read by nothing.

Expand only: a new table no previous image reads, so it declares no floor.

Revision ID: 0040
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

_TURNS = "commit_turns"


def upgrade() -> None:
    op.create_table(
        _TURNS,
        sa.Column("table_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True),
        # '' for main, else the branch as Lance records it.
        sa.Column("ref", sa.Text(collation="C"), primary_key=True),
        # A door's own token, or '<caller>#<transaction>' for a turn handed to a stock writer.
        sa.Column("token", sa.Text(collation="C"), nullable=False),
        # The stock writer's caller a turn was handed to; NULL for a door's own.
        sa.Column("handed_to", sa.Text, nullable=True),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("token <> ''", name="commit_turns_token"),
        sa.CheckConstraint("expires_at > taken_at", name="commit_turns_expiry"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog takes, overwrites, reads and releases turns; the primary key
    # is the only index a take, a read and the foreign key's cascade need.
    grant("SELECT, INSERT, UPDATE, DELETE", _TURNS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
