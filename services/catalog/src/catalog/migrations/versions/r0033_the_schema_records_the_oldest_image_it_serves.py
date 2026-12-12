"""The schema records its floor: the oldest image head that is still right for it (ADR 0230 §11).

One row, ``rask.schema_floor.serves_from``, beside Alembic's own version table. A revision declares the floor the
schema has once it is applied, as the module constant ``serves_from`` (:data:`catalog.core.schema.SERVES_FROM`), and
the migration environment writes it in the transaction that applies the revision; a revision that declares none leaves
the floor where it was. A revision that only expands declares none. A contract step, one that leaves an image older
than X wrong for the schema, raises the floor to X.

The floor this revision sets is ``0032``: revision 0032 added ``judge`` to ``governed_objects.owed_step``'s ``CHECK``,
and an image whose head is 0031 reads that column into a closed ``Literal`` without it
(``lakehouse.records.governed_objects.OwedStep`` at ``e7377ad31^``), so no image below 0032 is right for the schema as it
stands. This revision only adds a table the image at 0032 never reads, so that image stays right for it.

A starting pod whose image does not know the schema's revision starts when the floor is a revision of its own chain
(:func:`catalog.core.schema.require_schema`), so the catalog and maintenance read the row as they read the revision.

Revision ID: 0033
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

serves_from = "0032"

_FLOOR = "schema_floor"


def upgrade() -> None:
    op.create_table(
        _FLOOR,
        # The one row's key: a table of one row by construction, so the floor is never ambiguous.
        sa.Column("singleton", sa.Boolean, primary_key=True, server_default=sa.true()),
        sa.Column("serves_from", sa.Text(collation="C"), nullable=False),
        sa.CheckConstraint("singleton", name="schema_floor_one_row"),
        sa.CheckConstraint("serves_from <> ''", name="schema_floor_named"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: both read it at their start, as they read the revision, and only the
    # migrator writes it.
    grant("SELECT", _FLOOR, to="catalog")
    grant("SELECT", _FLOOR, to="maintenance")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
