"""What the catalog keeps beside a table's version log so that every committed version is announced are rows (ADR 0230 §4).

Three kinds, each a row under its table's row in ``rask.governed_objects``, so the table's ending deletes them in the
statement that deletes the table's row (`catalog.services.commit_rows`):

- ``commit_authors``: the caller the catalog authorized one commit for, at the ref and version it was made for (ADR
  0187). The key is the create-if-absent: a transaction recorded at a version is never recorded again for another caller
  or ref. ``manifest`` is the SHA-256 of the manifest the catalog judged, for a record written before its finalize.
- ``commit_pending``: a door's filing that it is about to commit to the table ([[XC-204]]), which the commit reconciler's
  tick reads its tables from, on the database's clock.
- ``commit_marks``: for each ref of a table, the highest version up to which no version is left to announce.

Nothing is migrated (ADR 0230 §13, owner 2026-12-13): the records the control root kept are not read again, and every
table's marks start empty, so the first pass of each table reads its retained versions inside the horizon
(``LANCE_COMMIT_RECONCILE_HORIZON_SECONDS``, a day) and confirms every older one unread. Inside that day, a version whose
author only an old pod recorded on the store is counted unauthored once where its announcement must be judged: a lost
announcement, a door's floor raise (announced nowhere and judged by its author alone), and a registered table's
pre-register versions, whose register marked them on the store.

Expand only: three new tables no previous image reads, so it declares no floor.

Revision ID: 0037
"""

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


def _table_uuid(*, primary_key: bool) -> sa.Column:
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
        # `''` for main, else `<branch>@<incarnation>`: a branch created again under its name numbers its versions again.
        sa.Column("ref", sa.Text(collation="C"), nullable=False),
        sa.Column("author", sa.Text, nullable=False),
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
    # The tick reads every table's filings and the lapsed ones by age.
    op.create_index("commit_pending_of_table", _PENDING, ["table_uuid", "filed_at"], schema=SCHEMA)
    op.create_table(
        _MARKS,
        _table_uuid(primary_key=True),
        sa.Column("ref", sa.Text(collation="C"), primary_key=True),
        sa.Column("version", sa.BigInteger, nullable=False),
        sa.CheckConstraint("version >= 0", name="commit_marks_version"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the tables: only the catalog's role touches them. An author is written once and
    # deleted once its version is confirmed announced; a filing is written once and deleted once it lapsed; a mark moves,
    # and is dropped where it stood above its ref's head. The table's ending deletes all three by cascade, which runs with the owner's rights.
    grant("SELECT, INSERT, DELETE", _AUTHORS, to="catalog")
    grant("SELECT, INSERT, DELETE", _PENDING, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _MARKS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
