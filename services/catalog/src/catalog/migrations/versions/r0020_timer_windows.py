"""Each fixed timer's last claimed window is a row (ADR 0230 §1).

A replica runs a timer's window only while it holds the timer's session lock, a lock of the database that ends with the
login holding it, and only after its claim of the window lands: one conditional upsert of this row, on the database's
clock, which every replica shares. So a window runs once however many replicas turn in it, and a timer's work runs on one
replica at a time.

Nothing is migrated (ADR 0230 §13): the claim records the control root kept are not read again.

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
        # When the claimed window began on the database's clock.
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        # The replica that claimed it: its pod's host name.
        sa.Column("claimed_by", sa.Text, nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("timer <> '' AND claimed_by <> ''", name="timer_windows_named"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: only the catalog's timers claim windows, and no row is deleted.
    grant("SELECT, INSERT, UPDATE", _WINDOWS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
