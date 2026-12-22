"""The `Idempotency-Key` of each keyed request, with its answer once it has one.

An attempt holds a key `in_progress` until `held_until`, a lease its request renews. `done` keeps the answer, and
`released` is a key a refusal gave back. Records kept on the object store before this revision are not copied.

Revision ID: 0021
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_KEYS = "idempotency_keys"


def upgrade() -> None:
    op.create_table(
        _KEYS,
        # A digest of the caller's subject, so a key is its caller's own.
        sa.Column("scope", sa.Text(collation="C"), primary_key=True),
        sa.Column("key", sa.Uuid, primary_key=True),
        sa.Column("endpoint", sa.Text(collation="C"), nullable=False),
        sa.Column("target", sa.Text(collation="C"), nullable=False),
        # Of the request the key was first sent with.
        sa.Column("digest", sa.Text(collation="C"), nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("attempt", sa.Text(collation="C"), nullable=False),
        sa.Column("held_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("captured", JSONB, nullable=True),
        sa.Column("intent", JSONB, nullable=True),
        sa.Column("status", sa.Integer, nullable=True),
        sa.Column("body", JSONB, nullable=True),
        # The table versions the attempts meant to commit, each written before its commit. A resend looks for the key in
        # these versions, to learn whether the write landed.
        sa.Column("planned_versions", sa.ARRAY(sa.BigInteger), nullable=False, server_default="{}"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('in_progress', 'released', 'done')", name="idempotency_keys_state"),
        sa.CheckConstraint("scope ~ '^[a-z0-9]{1,64}$'", name="idempotency_keys_scope"),
        sa.CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="idempotency_keys_digest"),
        sa.CheckConstraint("endpoint <> '' AND target <> '' AND attempt <> ''", name="idempotency_keys_named"),
        sa.CheckConstraint("(state = 'in_progress') = (held_until IS NOT NULL)", name="idempotency_keys_held"),
        sa.CheckConstraint("(state = 'done') = (status IS NOT NULL)", name="idempotency_keys_answered"),
        sa.CheckConstraint("intent IS NULL OR state = 'in_progress'", name="idempotency_keys_intent"),
        sa.CheckConstraint("0 <= ALL(planned_versions)", name="idempotency_keys_planned"),
        schema=SCHEMA,
    )
    op.create_index("idempotency_keys_expiry", _KEYS, ["expires_at"], schema=SCHEMA)
    grant("SELECT, INSERT, UPDATE, DELETE", _KEYS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
