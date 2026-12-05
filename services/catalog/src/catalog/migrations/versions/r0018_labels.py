"""A project's label definitions and the labels its tables and namespaces carry are rows (ADR 0230 §1, ADR 0211).

A definition is a row of its project, so the project's end deletes its definitions in the transaction that deletes the
project's row. A label an object carries is a row under the object's own row in ``rask.governed_objects`` and under its
definition's row, so the object's end and the definition's delete each remove it in their own transaction, and a name
defined again starts with no label attached. Each label row names its definition's project (the pair is one foreign
key) and its object's kind, so a project's labelled objects are listed, in the order of their kinds and uuids, from
that project's rows alone.

Nothing is migrated (ADR 0230 §13): the definitions and labels the control root kept are not read again.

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
        # The pair a label row's foreign key names, so a label lies in its definition's project.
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
        # A marker's is NULL.
        sa.Column("value", sa.Text, nullable=True),
        # The object's name when the label was set: a namespace is named by it; a table by its row's name now.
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
    # A project's labelled objects, in the listing's order; and a definition's carriers, which its delete reads.
    op.create_index("labels_listing", _LABELS, ["project", "kind", "object_uuid"], schema=SCHEMA)
    op.create_index("labels_by_definition", _LABELS, ["definition"], schema=SCHEMA)
    # Least privilege, reviewed with the tables: only the catalog's doors read and write labels.
    grant("SELECT, INSERT, UPDATE, DELETE", _DEFINITIONS, to="catalog")
    grant("SELECT, INSERT, UPDATE, DELETE", _LABELS, to="catalog")


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
