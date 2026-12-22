"""The maintenance work each table is due, and when each dataset was last maintained.

Records kept on the object store before this revision are not copied, so after it every dataset is maintained at once.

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
        # A `lakehouse.records.maintenance_due.DueRecord`.
        sa.Column("due", JSONB, nullable=False),
        sa.CheckConstraint("jsonb_typeof(due) = 'object'", name="maintenance_due_object"),
        schema=SCHEMA,
    )
    op.create_table(
        _STAMPS,
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False),
        # The dataset's location. Each branch is a dataset of its own.
        sa.Column("dataset", sa.Text(collation="C"), nullable=False),
        # The policy the pass ran under, `<kind>:<key>`. Under another policy the row does not count.
        sa.Column("policy", sa.Text, nullable=False),
        sa.Column("maintained_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("object_uuid", "dataset", name="cadence_stamps_pkey"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE, DELETE", _DUE, to="maintenance")
    grant("SELECT, INSERT, UPDATE, DELETE", _STAMPS, to="maintenance")
    grant("SELECT", _DUE, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
