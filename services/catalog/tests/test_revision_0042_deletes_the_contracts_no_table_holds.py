"""Revision 0042 deletes each data contract whose table has no row, and ties the others to their table's row."""

import uuid

import psycopg

from tests.postgres_server import PostgresDatabase, PostgresServer


def test_revision_0042_keeps_only_a_standing_tables_contract_which_then_goes_with_its_row(
    postgres: PostgresServer, postgres_database: PostgresDatabase
) -> None:
    standing, ended = uuid.uuid4(), uuid.uuid4()
    postgres.database_at(postgres_database, "0041")
    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        superuser.execute(
            "INSERT INTO rask.governed_objects (object_uuid, kind, name, claimed_path, catalog_laid_out) VALUES (%s, 'table', 'acme$db$t', 'acme/t', true)",
            (standing,),
        )
        with superuser.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO rask.contracts (table_uuid, document, version, set_by) VALUES (%s, '{\"id\": \"c\"}', 4, 'user:ada')", [(standing,), (ended,)]
            )

    postgres.migrate_to(postgres_database, "0042")

    with psycopg.connect(postgres_database.url) as superuser:
        kept = superuser.execute("SELECT table_uuid, document, version, set_by FROM rask.contracts").fetchall()
        superuser.execute("DELETE FROM rask.governed_objects WHERE object_uuid = %s", (standing,))
        left = superuser.execute("SELECT count(*) FROM rask.contracts").fetchone()
    assert (kept, left) == ([(standing, {"id": "c"}, 4, "user:ada")], (0,))
