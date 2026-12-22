"""The events the catalog owes the bus, each written in the transaction of the change it announces and then sent.

An `intended` row is written before a change that is no row of this database. It becomes owed once `evidence` shows that
the change happened.

Revision ID: 0007
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "events_owed",
        # The event's id, by which the bus drops a second copy.
        sa.Column("event_id", sa.Text(collation="C"), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("topic", sa.Text, nullable=False),
        # The signed event as it is sent. Text, because jsonb would reorder the bytes the signature covers.
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("filing", sa.Uuid, nullable=True),
        sa.Column("evidence", JSONB, nullable=True),
        sa.Column("owed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refusal", sa.Text, nullable=True),
        sa.CheckConstraint("topic IN ('control', 'lineage')", name="events_owed_topic"),
        sa.CheckConstraint("state IN ('intended', 'owed', 'sent', 'refused')", name="events_owed_state"),
        sa.CheckConstraint("(state IN ('sent', 'refused')) = (settled_at IS NOT NULL)", name="events_owed_settled"),
        sa.CheckConstraint("(state = 'refused') = (refusal IS NOT NULL)", name="events_owed_refusal"),
        sa.CheckConstraint("state <> 'intended' OR (filing IS NOT NULL AND evidence IS NOT NULL)", name="events_owed_intended"),
        sa.CheckConstraint("evidence IS NULL OR jsonb_typeof(evidence) = 'object'", name="events_owed_evidence_object"),
        schema=SCHEMA,
    )
    # Postgres uses a partial index only for a query whose condition implies the index's, so change the two together.
    op.create_index("events_owed_owed", "events_owed", ["seq"], schema=SCHEMA, postgresql_where=sa.text("state = 'owed'"))
    op.create_index("events_owed_intended", "events_owed", ["owed_at"], schema=SCHEMA, postgresql_where=sa.text("state = 'intended'"))
    op.create_index("events_owed_refused", "events_owed", ["seq"], schema=SCHEMA, postgresql_where=sa.text("state = 'refused'"))
    op.create_index("events_owed_sent", "events_owed", ["settled_at"], schema=SCHEMA, postgresql_where=sa.text("state = 'sent'"))
    grant("SELECT, INSERT, UPDATE, DELETE", "events_owed", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
