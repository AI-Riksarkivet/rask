"""The labels each project defines, and the labels its tables and namespaces carry.

Records kept on the object store before this revision are not copied.

Revision ID: 0018
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

from catalog.core.schema import grant
from lakehouse.database import SCHEMA


revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

_DEFINITIONS = "label_definitions"
_LABELS = "labels"


def upgrade() -> None:
    op.create_table(
        _DEFINITIONS,
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("project", sa.Text(collation="C"), sa.ForeignKey(f"{SCHEMA}.projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.Text(collation="C"), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("scope", ARRAY(sa.Text(collation="C")), nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("allowed_values", ARRAY(sa.Text), nullable=True),
        sa.Column("defined_by", sa.Text, nullable=True),
        sa.Column("defined_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.UniqueConstraint("project", "name", name="label_definitions_name"),
        # The target of `labels_definition` below, which keeps a label in its definition's project.
        sa.UniqueConstraint("id", "project", name="label_definitions_of_project"),
        sa.CheckConstraint("name <> ''", name="label_definitions_named"),
        sa.CheckConstraint("cardinality(scope) > 0 AND scope <@ ARRAY['namespace', 'table']::text[]", name="label_definitions_scope"),
        sa.CheckConstraint("kind IN ('marker', 'free_text', 'enumerated')", name="label_definitions_kind"),
        sa.CheckConstraint(
            "(kind = 'enumerated') = (allowed_values IS NOT NULL) AND coalesce(cardinality(allowed_values), 1) > 0", name="label_definitions_values"
        ),
        schema=SCHEMA,
    )
    op.create_table(
        _LABELS,
        sa.Column("object_uuid", sa.Uuid, sa.ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False),
        sa.Column("definition", sa.Uuid, nullable=False),
        sa.Column("project", sa.Text(collation="C"), nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        # Null for a marker.
        sa.Column("value", sa.Text, nullable=True),
        # The object's name when the label was set. A table may have been renamed since; its own row holds its name.
        sa.Column("object_name", sa.Text(collation="C"), nullable=False),
        sa.Column("set_by", sa.Text, nullable=True),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")),
        sa.PrimaryKeyConstraint("object_uuid", "definition", name="labels_pkey"),
        sa.ForeignKeyConstraint(
            ["definition", "project"], [f"{SCHEMA}.{_DEFINITIONS}.id", f"{SCHEMA}.{_DEFINITIONS}.project"], name="labels_definition", ondelete="CASCADE"
        ),
        sa.CheckConstraint("kind IN ('table', 'namespace')", name="labels_kind"),
        sa.CheckConstraint("object_name <> ''", name="labels_object_named"),
        schema=SCHEMA,
    )
    op.create_index("labels_listing", _LABELS, ["project", "kind", "object_uuid"], schema=SCHEMA)
    op.create_index("labels_by_definition", _LABELS, ["definition"], schema=SCHEMA)
    grant("SELECT, INSERT, UPDATE, DELETE", _DEFINITIONS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _LABELS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
