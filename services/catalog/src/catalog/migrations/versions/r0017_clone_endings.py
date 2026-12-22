"""The clones whose tags on their source tables are still to be removed.

A shallow clone keeps its sources' files by a tag on each source, which Lance never removes. A row is written before the
tags may be left behind and deleted once they are gone, so another request can finish the work of one that stopped.
Records kept on the object store before this revision are not copied.

Revision ID: 0017
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_TABLE = "clone_endings"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        # The SHA-256 of the clone's decoded location, which its tags are named by.
        sa.Column("digest", sa.Text(collation="C"), primary_key=True),
        # The token of the request that wrote the row.
        sa.Column("filing", sa.Text(collation="C"), primary_key=True),
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        sa.Column("holder", sa.Text(collation="C"), nullable=False),
        sa.Column("table_uuid", sa.Uuid, nullable=True),
        sa.Column("sources", ARRAY(sa.Text(collation="C")), nullable=False),
        sa.Column("forget_record", sa.Boolean, nullable=False),
        sa.Column("door", sa.Text, nullable=False),
        # The row's age is judged on the database's clock, which all replicas share.
        sa.Column("filed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("finishing_by", sa.Text, nullable=True),
        sa.Column("finishing_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="clone_endings_digest"),
        sa.CheckConstraint("filing ~ '^[0-9a-f]{32}$'", name="clone_endings_filing"),
        sa.CheckConstraint("location <> '' AND holder <> '' AND door <> ''", name="clone_endings_named"),
        sa.CheckConstraint("cardinality(sources) > 0", name="clone_endings_sources"),
        sa.CheckConstraint("(finishing_by IS NULL) = (finishing_since IS NULL)", name="clone_endings_finishing"),
        schema=SCHEMA,
    )
    grant("SELECT, INSERT, UPDATE, DELETE", _TABLE, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
