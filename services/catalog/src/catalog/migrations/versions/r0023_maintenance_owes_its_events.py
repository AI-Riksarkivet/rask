"""Maintenance may write the events it owes, and the catalog sends them.

Do not widen the grant. With these four columns the constraints of revision 0007 let maintenance insert only an `owed`
row, so it can neither read an event nor mark one as sent.

Revision ID: 0023
"""

from catalog.core.schema import grant


revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    grant("INSERT (event_id, topic, body, state)", "events_owed", to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
