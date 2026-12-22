"""A table's row holds its location and its name, and a data directory outside that location has a row of its own.

This deletes the `governed_objects` row of every table, because an older row has no location to take. The catalog
cannot identify a table without a row, so the estate admin then has to deregister each one.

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
        # Under this collation the range from `p/` to `p0` holds exactly the paths beneath `p`.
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
        (
            "governed_objects_claim",
            "(kind = 'table') = (claimed_path IS NOT NULL) AND (kind = 'table') = (name IS NOT NULL) AND (kind = 'table') = (catalog_laid_out IS NOT NULL)",
        ),
        # Stored decoded and with no trailing slash, so one location has one spelling.
        ("governed_objects_claimed_path", "claimed_path IS NULL OR (claimed_path <> '' AND right(claimed_path, 1) <> '/')"),
        ("governed_objects_owed_step", "owed_step IN ('create', 'register', 'rename', 'deregister', 'drop', 'undrop', 'release')"),
        ("governed_objects_owed_dropped", "owed_step IS NULL OR (owed_step IN ('drop', 'undrop', 'release')) = (dropped_at IS NOT NULL)"),
        ("governed_objects_owed_detail", "owed_detail IS NULL OR (owed_step IS NOT NULL AND jsonb_typeof(owed_detail) = 'object')"),
        ("governed_objects_revision", "revision >= 1"),
    ):
        op.create_check_constraint(name, _TABLE, condition, schema=SCHEMA)
    # This stops two tables at one location. A location inside another is stopped by the code that claims it, under a lock.
    op.create_index("governed_objects_claimed_path", _TABLE, ["claimed_path"], unique=True, schema=SCHEMA)
    op.create_table(
        _DIRECTORIES,
        sa.Column("path", sa.Text(collation="C"), primary_key=True),
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.{_TABLE}.object_uuid", ondelete="CASCADE"), nullable=False),
        sa.CheckConstraint("path <> '' AND right(path, 1) <> '/'", name="data_directories_path"),
        schema=SCHEMA,
    )
    op.create_index("data_directories_by_table", _DIRECTORIES, ["object_uuid"], schema=SCHEMA)
    grant("SELECT, INSERT, DELETE", _DIRECTORIES, to="catalog")
    grant("SELECT", _DIRECTORIES, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
