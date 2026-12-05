"""Maintenance writes its events as rows the catalog relays, and publishes none (ADR 0230 §7 and §9).

Its role may insert a row of ``rask.events_owed`` naming only the event's id, its topic, its signed envelope and its
state, and nothing else of the table: no read, update or delete. The constraints revision 0007 made leave such a row one
state, ``owed``: a ``sent`` or ``refused`` row needs the settlement and refusal columns, and an ``intended`` row a filing
and evidence, none of which it may write. So maintenance can neither settle, hide nor read an event, and the catalog's
relay, which verifies each row's signer before it publishes, is the only publisher of a row.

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
