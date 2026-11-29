"""The events the catalog owes the bus: one row an event, written in the transaction of the change it announces, relayed
to the bus and marked sent (ADR 0230 §7).

The ``intended`` state, the ``filing`` and ``evidence`` columns and their index are the table's design for an event
written before the change it announces, whose writer is a later revision of the code; a revision is never taken back, so
the table holds them from its first one.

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
        # The envelope's id, the message id the stream deduplicates on; compared by code point, as every key is (0006).
        sa.Column("event_id", sa.Text(collation="C"), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False),
        sa.Column("topic", sa.Text, nullable=False),
        # The signed envelope exactly as it is published: text, since a signature covers bytes a jsonb would reorder.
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
    # Each index matches its reader's predicate exactly, so the planner can prove the query implies it: the relay reads
    # the owed rows in the order they were written, and a judge the intended rows past their lease.
    op.create_index("events_owed_owed", "events_owed", ["seq"], schema=SCHEMA, postgresql_where=sa.text("state = 'owed'"))
    op.create_index("events_owed_intended", "events_owed", ["owed_at"], schema=SCHEMA, postgresql_where=sa.text("state = 'intended'"))
    # The refused rows' door pages by seq, and a prune finds the sent rows by when they were settled.
    op.create_index("events_owed_refused", "events_owed", ["seq"], schema=SCHEMA, postgresql_where=sa.text("state = 'refused'"))
    op.create_index("events_owed_sent", "events_owed", ["settled_at"], schema=SCHEMA, postgresql_where=sa.text("state = 'sent'"))
    # Least privilege, reviewed with the table: only the catalog writes, relays, settles and prunes the events it owes;
    # maintenance holds no grant on it until it writes events of its own here.
    grant("SELECT, INSERT, UPDATE, DELETE", "events_owed", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
