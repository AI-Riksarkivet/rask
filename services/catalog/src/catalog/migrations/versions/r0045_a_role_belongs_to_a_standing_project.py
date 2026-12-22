"""A role names a project that exists, by a foreign key, so the database refuses to delete a project that still has one.

This deletes every role whose project has no row, since the key would refuse it. Its tuples stay in OpenFGA and open
nothing: a role is granted only on its own project and what lies in it, which are gone, no door reaches a role without its
row, and its uuid is never given out again. Both tables are locked first, in the order a role's create takes them, so no
such role is committed between the delete and the key. The previous image runs against the new schema, so there is no floor.

Revision ID: 0045
"""

from alembic import op

from lakehouse.database import SCHEMA


revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(f"LOCK TABLE {SCHEMA}.projects, {SCHEMA}.roles IN SHARE ROW EXCLUSIVE MODE")
    op.execute(
        f"DELETE FROM {SCHEMA}.roles r WHERE NOT EXISTS (SELECT 1 FROM {SCHEMA}.projects p WHERE p.id = r.project)"  # noqa: S608 — the schema's own name, a constant
    )
    op.create_foreign_key("roles_project_fkey", "roles", "projects", ["project"], ["id"], source_schema=SCHEMA, referent_schema=SCHEMA)


def downgrade() -> None:
    raise NotImplementedError("the catalog's database schema has no down migrations: a release moves it forward only")
