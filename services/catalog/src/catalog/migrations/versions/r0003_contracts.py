"""The data contract each table holds: one row a table, its document as set and the version a set compares.

Revision ID: 0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contracts",
        sa.Column("table_uuid", sa.Uuid, primary_key=True),
        sa.Column("document", JSONB, nullable=False),
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.Column("set_by", sa.Text, nullable=True),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("jsonb_typeof(document) = 'object'", name="contracts_document_object"),
        sa.CheckConstraint("version >= 1", name="contracts_version_counted"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog reads a table's contract where a commit is judged and at its
    # describe door, sets it (a first set inserts, a later one replaces) and deletes it; maintenance reads no contract.
    grant("SELECT, INSERT, UPDATE, DELETE", "contracts", to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
