"""A warehouse create claims its id and bucket in the database before it touches the store.

A bucket the catalog makes carries its warehouse's mark, and a create over a bucket that stands is admitted only on that
mark. Making a bucket and marking it are two store calls, so a second create of the same warehouse reading the bucket
between them finds it standing and unmarked, which tells it nothing about who made it. The create's claim is a row of
``rask.warehouses`` that does not stand (``deleted_at`` set, so no read of a standing warehouse serves it), filed before
the store is read and held by the create's attempt (``claim_attempt``) from ``claim_since``, on the database's clock, for
the lease a request is given. Only the holder touches the store: another create of the warehouse is told to retry while
the claim is held, and past the lease takes it over, and the catalog's timer withdraws it.

The two claim columns are ``NULL`` on every row that is not a claim: a warehouse that stands, or one deleted with its
bytes kept. The catalog's table-level grants on ``rask.warehouses`` cover them, and maintenance reads them with the rest.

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
