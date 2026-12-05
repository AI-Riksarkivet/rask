"""Maintenance's own records are rows (ADR 0230 §1 and §9): a table's due work and the stamp of each dataset's last pass.

Each is a row under its table's row in ``rask.governed_objects``, so the table's ending deletes them in the transaction
that deletes the table's row and no reader finds one its table outlived. Maintenance writes both and reads both; the
catalog reads the due list for its door and writes neither. Maintenance's role holds no write on any row the catalog
governs, so the database refuses it anything else.

Nothing is migrated (ADR 0230 §13): the due records and stamps the control root kept are not read again. A table's next
pass writes its due row, and a dataset with no stamp is maintained at once.

Revision ID: 0022
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_DUE = "maintenance_due"
_STAMPS = "cadence_stamps"


def upgrade() -> None:
    op.create_table(
        _DUE,
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True),
        # The table's due work as maintenance measured it (`lakehouse.records.maintenance_due.DueRecord`).
        sa.Column("due", JSONB, nullable=False),
        sa.CheckConstraint("jsonb_typeof(due) = 'object'", name="maintenance_due_object"),
        schema=SCHEMA,
    )
    op.create_table(
        _STAMPS,
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False),
        # The dataset's location: a branch is a dataset of its own under its table's uuid, paced on its own.
        sa.Column("dataset", sa.Text(collation="C"), nullable=False),
        # The policy the pass ran under, `<kind>:<key>`: a stamp taken under another policy paces nothing.
        sa.Column("policy", sa.Text, nullable=False),
        sa.Column("maintained_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("object_uuid", "dataset", name="cadence_stamps_pkey"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the tables: maintenance keeps both; the catalog's due door reads the due list.
    grant("SELECT, INSERT, UPDATE, DELETE", _DUE, to="maintenance")
    grant("SELECT, INSERT, UPDATE, DELETE", _STAMPS, to="maintenance")
    grant("SELECT", _DUE, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
