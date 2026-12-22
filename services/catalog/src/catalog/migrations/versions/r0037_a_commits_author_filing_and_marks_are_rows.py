"""What the commit reconcile needs to announce every committed version.

`commit_authors` holds the caller each commit was authorized for. `commit_pending` holds the commits a request is about to
make. `commit_marks` holds, for each branch of a table, the version up to which every one is announced.

Records kept on the object store before this revision are not copied. So the first pass over each table reads its versions
of the last `LANCE_COMMIT_RECONCILE_HORIZON_SECONDS` (a day) and takes the older ones as announced. A version of that day
whose author only the previous image recorded may be counted once as having none.

Revision ID: 0037
"""

from uuid import UUID

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

_AUTHORS = "commit_authors"
_PENDING = "commit_pending"
_MARKS = "commit_marks"


def _table_uuid(*, primary_key: bool) -> sa.Column[UUID]:
    return sa.Column(
        "table_uuid",
        sa.Uuid,
        sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"),
        primary_key=primary_key,
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        _AUTHORS,
        _table_uuid(primary_key=True),
        sa.Column("transaction_uuid", sa.Uuid, primary_key=True),
        sa.Column("version", sa.BigInteger, primary_key=True),
        # `''` for main, else `<branch>@<incarnation>`, since a branch created again repeats its version numbers.
        sa.Column("ref", sa.Text(collation="C"), nullable=False),
        sa.Column("author", sa.Text, nullable=False),
        # The SHA-256 of the manifest the catalog judged, when the row was written before the commit was finalized.
        sa.Column("manifest", sa.Text(collation="C"), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.CheckConstraint("version >= 0", name="commit_authors_version"),
        sa.CheckConstraint("manifest ~ '^[0-9a-f]{64}$'", name="commit_authors_manifest"),
        schema=SCHEMA,
    )
    op.create_table(
        _PENDING,
        sa.Column("filing", sa.Uuid, primary_key=True),
        _table_uuid(primary_key=False),
        sa.Column("location", sa.Text, nullable=False),
        sa.Column("filed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        schema=SCHEMA,
    )
    op.create_index("commit_pending_of_table", _PENDING, ["table_uuid", "filed_at"], schema=SCHEMA)
    op.create_table(
        _MARKS,
        _table_uuid(primary_key=True),
        sa.Column("ref", sa.Text(collation="C"), primary_key=True),
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.CheckConstraint("version >= 0", name="commit_marks_version"),
        schema=SCHEMA,
    )
    # No UPDATE on the authors: the caller recorded for a commit never changes.
    grant("SELECT, INSERT, DELETE", _AUTHORS, to="catalog")
    grant("SELECT, INSERT, DELETE", _PENDING, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _MARKS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
