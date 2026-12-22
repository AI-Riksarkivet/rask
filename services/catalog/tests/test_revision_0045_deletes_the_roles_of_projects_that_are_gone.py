"""Revision 0045 deletes each role whose project has no row, and keeps the others from outliving their project."""

import uuid

import psycopg
import pytest

from tests.postgres_server import PostgresDatabase, PostgresServer


def test_revision_0045_keeps_only_a_standing_projects_role_which_then_keeps_the_project(postgres: PostgresServer, postgres_database: PostgresDatabase) -> None:
    standing, orphaned = uuid.uuid4(), uuid.uuid4()
    postgres.database_at(postgres_database, "0044")
    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        superuser.execute("INSERT INTO rask.projects (id) VALUES ('acme')")
        with superuser.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO rask.roles (id, project, name, created_by) VALUES (%s, %s, 'readers', 'user:ada')", [(standing, "acme"), (orphaned, "gone")]
            )

    postgres.migrate_to(postgres_database, "0045")

    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        kept = superuser.execute("SELECT id, project, name FROM rask.roles").fetchall()
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            superuser.execute("DELETE FROM rask.projects WHERE id = 'acme'")
    assert kept == [(standing, "acme", "readers")]
