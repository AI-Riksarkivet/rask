"""The last window each of the catalog's timers claimed, so that one replica runs each window, once.

Records kept on the object store before this revision are not copied.

Revision ID: 0020
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

_WINDOWS = "timer_windows"


def upgrade() -> None:
    op.create_table(
        _WINDOWS,
        sa.Column("timer", sa.Text(collation="C"), primary_key=True),
        # On the database's clock, which all replicas share.
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        # The host name of the replica's pod.
        sa.Column("claimed_by", sa.Text, nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("timer <> '' AND claimed_by <> ''", name="timer_windows_named"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE", _WINDOWS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
