"""The end of a registered clone, filed by the door that ends it and removed once its holds are released, is a row (ADR
0230 §1, ADR 0198 §1).

A shallow clone keeps each source's files alive by a tag on the source, which Lance leaves to its writer: it "relies on
continued source retention, such as a source tag, and does not independently extend object lifetime"
(``lance_docs/lance/format/table/blob.md``). The tag stays Lance's; when to remove it is this row. A door ending the
clone writes it in the transaction of its mark on the clone's row, a registration before its first tag, and each removes
it once the tags are released; one a door left is finished by the catalog's finish door, which takes it over under a
token and an instant of its own and deletes it last.

A row is addressed as the finish door addresses it: the SHA-256 of the clone's decoded location, under which its tags and
claim are named, and the filing request's token. Nothing is migrated (ADR 0230 §13): the endings the control root kept
are not read again.

Revision ID: 0017
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

_TABLE = "clone_endings"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("digest", sa.Text(collation="C"), primary_key=True),
        sa.Column("filing", sa.Text(collation="C"), primary_key=True),
        # As the door read it: what the claim, the base record and the tags' name are keyed off.
        sa.Column("location", sa.Text(collation="C"), nullable=False),
        sa.Column("holder", sa.Text(collation="C"), nullable=False),
        sa.Column("table_uuid", sa.Uuid, nullable=True),
        sa.Column("sources", ARRAY(sa.Text(collation="C")), nullable=False),
        sa.Column("forget_record", sa.Boolean, nullable=False),
        sa.Column("door", sa.Text, nullable=False),
        # The database's clock at the filing, which every finish judges the ending's age on.
        sa.Column("filed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.Column("finishing_by", sa.Text, nullable=True),
        sa.Column("finishing_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="clone_endings_digest"),
        sa.CheckConstraint("filing ~ '^[0-9a-f]{32}$'", name="clone_endings_filing"),
        sa.CheckConstraint("location <> '' AND holder <> '' AND door <> ''", name="clone_endings_named"),
        # An ending names what it releases: a table that is no clone holds no tag and is filed none.
        sa.CheckConstraint("cardinality(sources) > 0", name="clone_endings_sources"),
        # A finish holds the ending since one instant.
        sa.CheckConstraint("(finishing_by IS NULL) = (finishing_since IS NULL)", name="clone_endings_finishing"),
        schema=SCHEMA,
    )
    # No index beyond the key: the table holds only the endings in flight, a handful, which the listing reads whole.
    # Least privilege, reviewed with the table: the catalog's doors file and remove an ending, and its finish door takes
    # one over and removes it. Maintenance holds none: it asks the finish door.
    grant("SELECT, INSERT, UPDATE, DELETE", _TABLE, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
