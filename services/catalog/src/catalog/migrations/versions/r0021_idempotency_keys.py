"""An `Idempotency-Key` is a row (ADR 0230 §1, [[LH-576]]).

A key is its caller's (``scope``, a digest of the subject) and is bound to one door acting on one object (``endpoint``,
``target``) and to the request it was first sent with (``digest``). An attempt holds it ``in_progress`` until
``held_until``, a lease on the database's clock its request renews while it runs and ends at once when it fails with a
fault, so a resend after a crash or a 5xx is judged without waiting for anything. A claim is one transaction: the row is
inserted, or locked and judged, so two attempts of one key never both hold it. ``done`` keeps the answer, ``released``
a claim given back by a refusal.

``planned_versions`` are the table versions the attempts of a row write planned, each recorded before its commit: the
commit carries the key, so a takeover reads only those versions for it instead of writing again.

A row outlives its last write by ``expires_at``; the catalog's own timer deletes rows past it in bounded batches, never
one an attempt holds. Nothing is migrated (ADR 0230 §13): the records the control root kept are not read again.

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
        sa.Column("scope", sa.Text(collation="C"), primary_key=True),
        sa.Column("key", sa.Uuid, primary_key=True),
        sa.Column("endpoint", sa.Text(collation="C"), nullable=False),
        sa.Column("target", sa.Text(collation="C"), nullable=False),
        sa.Column("digest", sa.Text(collation="C"), nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("attempt", sa.Text(collation="C"), nullable=False),
        sa.Column("held_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("captured", JSONB, nullable=True),
        sa.Column("intent", JSONB, nullable=True),
        sa.Column("status", sa.Integer, nullable=True),
        sa.Column("body", JSONB, nullable=True),
        sa.Column("planned_versions", sa.ARRAY(sa.BigInteger), nullable=False, server_default="{}"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('in_progress', 'released', 'done')", name="idempotency_keys_state"),
        sa.CheckConstraint("scope ~ '^[a-z0-9]{1,64}$'", name="idempotency_keys_scope"),
        sa.CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="idempotency_keys_digest"),
        sa.CheckConstraint("endpoint <> '' AND target <> '' AND attempt <> ''", name="idempotency_keys_named"),
        # An attempt holds the key until a lease ends; a key answered keeps its status; only a held key has an intent.
        sa.CheckConstraint("(state = 'in_progress') = (held_until IS NOT NULL)", name="idempotency_keys_held"),
        sa.CheckConstraint("(state = 'done') = (status IS NOT NULL)", name="idempotency_keys_answered"),
        sa.CheckConstraint("intent IS NULL OR state = 'in_progress'", name="idempotency_keys_intent"),
        sa.CheckConstraint("0 <= ALL(planned_versions)", name="idempotency_keys_planned"),
        schema=SCHEMA,
    )
    # The expiry timer's read: the rows past their lifetime, oldest first.
    op.create_index("idempotency_keys_expiry", _KEYS, ["expires_at"], schema=SCHEMA)
    # Least privilege, reviewed with the table: the catalog's keyed doors claim, renew, answer and give back a key, and its
    # expiry timer deletes one past its lifetime. Maintenance holds none.
    grant("SELECT, INSERT, UPDATE, DELETE", _KEYS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
