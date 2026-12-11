"""A create holds its warehouse's own row while it touches the store, and a delete is refused while it does.

A create of a warehouse that stands, or of one deleted with its bytes kept, marks its bucket for the warehouse whatever
the bucket carries, because the warehouse's row holds the bucket. The row has to go on holding it until the mark is
written: a delete with purge that ended the row meanwhile freed the bucket for another project's warehouse, whose mark
the create then overwrote. So such a create holds the warehouse's row for its attempt (``held_by``) from ``held_since``,
on the database's clock, for the lease a request is given, before it touches the store, and a delete's mark lands only
on a row no create holds. A create of a warehouse no row holds files a claim instead, as revision 0030 laid it out.

The hold has columns of its own, apart from a claim's: a row a release before this one reads stays what that release
meant by it, and its timer, which withdraws a claim by deleting the row, never reads a hold on a warehouse's own row.
Both columns are ``NULL`` on every row no create holds, on a claim among them, and a held row is never being deleted.
The catalog's table-level grants on ``rask.warehouses`` cover them, and maintenance reads them with the rest.

Revision ID: 0031
"""

import sqlalchemy as sa
from alembic import op

from lakehouse.database import SCHEMA


revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("warehouses", sa.Column("held_by", sa.Text(), nullable=True), schema=SCHEMA)
    op.add_column("warehouses", sa.Column("held_since", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.create_check_constraint(
        "warehouses_held",
        "warehouses",
        "(held_by IS NULL) = (held_since IS NULL) AND (held_by IS NULL OR (deleting_by IS NULL AND claim_attempt IS NULL))",
        schema=SCHEMA,
    )


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
