"""The name and email each principal's own verified token gave, so that a person can be found by them.

It grants nothing. The search matches a substring, which an ordinary index cannot serve, so it scans the table: about 4 ms
with 20,000 profiles.

Revision ID: 0035
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

_PROFILES = "principal_profiles"


def upgrade() -> None:
    op.create_table(
        _PROFILES,
        sa.Column("principal", sa.Text(collation="C"), primary_key=True),
        sa.Column("display_name", sa.Text, nullable=True),
        sa.Column("email", sa.Text, nullable=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('person', 'machine')", name="principal_profiles_kind"),
        sa.CheckConstraint("first_seen <= last_seen", name="principal_profiles_seen"),
        schema=SCHEMA,
    )
    # No DELETE: an offboarding empties the name and email and keeps the row.
    grant("SELECT, INSERT, UPDATE", _PROFILES, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
