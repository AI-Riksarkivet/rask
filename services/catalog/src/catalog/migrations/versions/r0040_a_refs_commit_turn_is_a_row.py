"""Which commit may finalize next on a table's main or branch, after a commit has lost a race there.

Deploy it inside a read-only window. The previous image keeps its turns on the object store and this one keeps them here,
so neither sees the other's, and two commits could hold a turn at once.

1. Deploy the running image with `readOnlyWindow: true`, and wait out the request deadline.
2. Deploy this image with the window still on.
3. Turn the window off.

The old turns are not copied: each lapses within 30 seconds. Nothing reads what is left under `_commit_turns/`.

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
        # Random for a commit the catalog makes, `<caller>#<transaction>` for a client's own commit.
        sa.Column("token", sa.Text(collation="C"), nullable=False),
        # The caller whose own commit holds the turn; null for a commit the catalog makes.
        sa.Column("handed_to", sa.Text, nullable=True),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("token <> ''", name="commit_turns_token"),
        sa.CheckConstraint("expires_at > taken_at", name="commit_turns_expiry"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE, DELETE", _TURNS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
