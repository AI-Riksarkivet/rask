"""A commit's author row names the person its caller wrote for (`x-lance-originator`), for an announcement made from it later.

`NULL` is a commit whose request named nobody, or one the previous image wrote.

Revision ID: 0044
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("commit_authors", sa.Column("originator", sa.Text(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
