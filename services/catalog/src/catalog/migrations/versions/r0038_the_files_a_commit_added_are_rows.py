"""The ETag and size of each file a commit added, by which maintenance finds a file that was replaced afterwards.

Records kept on the object store before this revision are not copied, so files committed earlier are no longer checked.

Revision ID: 0038
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

_FILES = "committed_files"


def upgrade() -> None:
    op.create_table(
        _FILES,
        sa.Column("table_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True),
        sa.Column("transaction_uuid", sa.Uuid, primary_key=True),
        # Relative to the table's root; a branch's files lie under `tree/<branch>/`.
        sa.Column("path", sa.Text(collation="C"), primary_key=True),
        sa.Column("etag", sa.Text, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("size >= 0", name="committed_files_size"),
        schema=SCHEMA,
    )
    # Maintenance may not insert: it could then record a replaced file as the committed one.
    grant("SELECT, INSERT, DELETE", _FILES, to="catalog")
    grant("SELECT, DELETE", _FILES, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
