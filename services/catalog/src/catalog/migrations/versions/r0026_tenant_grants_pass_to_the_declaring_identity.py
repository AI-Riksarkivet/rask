"""Every `converge` grant on a project or on a warehouse with a row becomes an `identity` grant.

Such a grant is declared through the API by the declaring identity, and the catalog would revoke it if it kept its old
source. An `identity` row is written for each, where there is none, and the `converge` row is deleted. The grants
themselves stay in force. The estate's own warehouse has no row, so its grants are left as they are.

Revision ID: 0026
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert

from lakehouse.database import SCHEMA


revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

_grants = sa.table("declared_grants", sa.column("object"), sa.column("relation"), sa.column("grantee"), sa.column("source"), schema=SCHEMA)
_warehouses = sa.table("warehouses", sa.column("id"), schema=SCHEMA)
_on_a_tenant = sa.and_(
    _grants.c.source == "converge",
    sa.or_(
        _grants.c.object.like("project:%"),
        sa.and_(_grants.c.object.like("warehouse:%"), sa.func.substr(_grants.c.object, 11).in_(sa.select(_warehouses.c.id))),
    ),
)


def upgrade() -> None:
    held = sa.select(_grants.c.object, _grants.c.relation, _grants.c.grantee, sa.literal("identity")).where(_on_a_tenant)
    op.execute(insert(_grants).from_select(["object", "relation", "grantee", "source"], held).on_conflict_do_nothing())
    op.execute(sa.delete(_grants).where(_on_a_tenant))


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
