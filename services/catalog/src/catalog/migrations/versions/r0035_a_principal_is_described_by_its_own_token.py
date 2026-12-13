"""A principal's profile: the name and email its own verified token gave, so a granter finds a person by them.

One row a principal, keyed by the principal key every grant and offboarding record names (``rask.principals``,
OpenFGA's ``user:`` object), written only at ``GET /management/v1/me`` from the caller's own verified token
(`catalog.services.principal_profiles`), and read by the principal search door. ``kind`` is derived from the principal's
idp id, as `lakehouse.governed.principal.Principal.is_machine` derives it, never from a claim. It holds no grant: a
profile describes who a principal is, and OpenFGA alone says what it may do. The offboarding door nulls the name and the
email in the transaction that records the deletion.

The table is the estate's people and machines, and the search reads it whole: a substring of a name, an email or a key is
matched case-insensitively, which no B-tree serves, and a trigram index would need ``pg_trgm``, an extension the
platform's Postgres must offer and its owner create. So no index beyond the key. Measured on Postgres 19.0 with 20,000
profiles (3.2 MB): a page of 51 is a sequential scan of 267 shared buffers and a top-N sort, 3.5 to 3.9 ms whether the
text matches 11 profiles, 111 or none.

Expand only: a new table no previous image reads, so it declares no floor.

Revision ID: 0035
"""

import sqlalchemy as sa
from alembic import op

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

_PROFILES = "principal_profiles"


def upgrade() -> None:
    op.create_table(
        _PROFILES,
        sa.Column("principal", sa.Text(collation="C"), primary_key=True),
        sa.Column("display_name", sa.Text, nullable=True),
        sa.Column("email", sa.Text, nullable=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('person', 'machine')", name="principal_profiles_kind"),
        sa.CheckConstraint("first_seen <= last_seen", name="principal_profiles_seen"),
        schema=SCHEMA,
    )
    # Least privilege, reviewed with the table: the catalog inserts a profile, moves it on a later sign-in and nulls its
    # name and email at offboarding, and deletes none; maintenance reads none.
    grant("SELECT, INSERT, UPDATE", _PROFILES, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
