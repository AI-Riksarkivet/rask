"""A table's location claim is columns of its own row, and a data directory's claim a row of its own (ADR 0230 §1).

Every table has a row from the door that brings it into being until its ending; the row holds the location it is the one
table at, the name ``__manifest`` holds it under, and the step a request owes on it while a change of its name is under
way. Nothing is migrated (ADR 0230 §13): a table's row from before this revision has no claim it could be given, so
every one is deleted, and a table left with no row is unidentified until the estate admin deregisters it.

Revision ID: 0015
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_TABLE = "governed_objects"
_DIRECTORIES = "data_directories"


def upgrade() -> None:
    governed = sa.table(_TABLE, sa.column("kind", sa.Text), schema=SCHEMA)
    op.execute(governed.delete().where(governed.c.kind == "table"))
    for column in (
        # Compared by code point, which in UTF-8 is byte order, so a range ``[p/, p0)`` is exactly the paths beneath ``p``.
        sa.Column("claimed_path", sa.Text(collation="C"), nullable=True),
        sa.Column("name", sa.Text(collation="C"), nullable=True),
        sa.Column("catalog_laid_out", sa.Boolean, nullable=True),
        sa.Column("revision", sa.BigInteger, nullable=False, server_default="1"),
        sa.Column("owed_detail", postgresql.JSONB, nullable=True),
    ):
        op.add_column(_TABLE, column, schema=SCHEMA)
    for name in ("governed_objects_owed_step", "governed_objects_owed_dropped"):
        op.drop_constraint(name, _TABLE, schema=SCHEMA, type_="check")
    for name, condition in (
        # A table's row is its claim, and a namespace's has none.
        (
            "governed_objects_claim",
            "(kind = 'table') = (claimed_path IS NOT NULL) AND (kind = 'table') = (name IS NOT NULL) AND (kind = 'table') = (catalog_laid_out IS NOT NULL)",
        ),
        # A claimed path is decoded and carries no trailing slash, so one location has one spelling here.
        ("governed_objects_claimed_path", "claimed_path IS NULL OR (claimed_path <> '' AND right(claimed_path, 1) <> '/')"),
        ("governed_objects_owed_step", "owed_step IN ('create', 'register', 'rename', 'deregister', 'drop', 'undrop', 'release')"),
        # A change of a live table's name is owed on a live row, and a drop's, an undrop's and a release's on a dropped one.
        ("governed_objects_owed_dropped", "owed_step IS NULL OR (owed_step IN ('drop', 'undrop', 'release')) = (dropped_at IS NOT NULL)"),
        ("governed_objects_owed_detail", "owed_detail IS NULL OR (owed_step IS NOT NULL AND jsonb_typeof(owed_detail) = 'object')"),
        ("governed_objects_revision", "revision >= 1"),
    ):
        op.create_check_constraint(name, _TABLE, condition, schema=SCHEMA)
    # The equal case of one table per location; the overlapping cases are the claim's lock and check.
    op.create_index("governed_objects_claimed_path", _TABLE, ["claimed_path"], unique=True, schema=SCHEMA)
    op.create_table(
        _DIRECTORIES,
        sa.Column("path", sa.Text(collation="C"), primary_key=True),
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.{_TABLE}.object_uuid", ondelete="CASCADE"), nullable=False),
        sa.CheckConstraint("path <> '' AND right(path, 1) <> '/'", name="data_directories_path"),
        schema=SCHEMA,
    )
    # A table's directories are read by its uuid where its ending deletes them and where maintenance reclaims them.
    op.create_index("data_directories_by_table", _DIRECTORIES, ["object_uuid"], schema=SCHEMA)
    # Least privilege, reviewed with the table: the catalog claims a table's directories with its location and its ending
    # deletes them with its row; maintenance reads which table holds a directory before it reclaims or deletes in it.
    grant("SELECT, INSERT, DELETE", _DIRECTORIES, to="catalog")
    grant("SELECT", _DIRECTORIES, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
