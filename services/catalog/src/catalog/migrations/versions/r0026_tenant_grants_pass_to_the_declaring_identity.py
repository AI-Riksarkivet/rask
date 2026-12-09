"""The grants the converge wrote on a tenant pass to the declaring identity (ADR 0235 §3).

The estate declaration the catalog converges names the estate's own grants alone: its administrators and its
services' roles, on the estate root and the estate's own warehouse. A tenant (a project, a warehouse) is declared as a
lakehouse resource, which the rask operator reconciles at the grant doors as the declaring identity. A ``converge``
row on a tenant's object is a grant the chart once declared, and the resource that now declares it is the identity's.

Each such row becomes the identity's: an ``identity`` row is written for its tuple where none stands, and the
``converge`` row deleted. The tuple stays held throughout, so a grant the operator adopts is one its resource's
removal revokes, as the identity takes back only a rung it recorded; deleted, the converge's next tick would revoke
every one of them, and the operator would write them again. A tenant's object is a project's, or a warehouse's that
has a row: the estate's own warehouse has none.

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
