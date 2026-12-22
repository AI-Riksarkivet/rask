"""A warehouse create claims its id and bucket in the database before it touches the store.

Making a bucket and marking it as the warehouse's are two calls to the store, and a second create of the same warehouse
between them could not tell whose bucket it is. A claim is a warehouse row with `deleted_at` set, held by one attempt for
a request's lease.

Revision ID: 0030
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("warehouses", sa.Column("claim_attempt", sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column("warehouses", sa.Column("claim_since", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        "warehouses_claim",
        "warehouses",
        "(claim_attempt IS NULL) = (claim_since IS NULL) AND (claim_attempt IS NULL OR (deleted_at IS NOT NULL AND deleting_by IS NULL))",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
