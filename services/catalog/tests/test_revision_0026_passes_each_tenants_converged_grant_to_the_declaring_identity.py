"""Revision 0026, applied to a database the previous release wrote at 0025, passes each grant the converge recorded on a
tenant's object to the declaring identity and leaves every other record as it stood (ADR 0230 §11, the expand/contract
rule's data revisions).

A tenant's object is a project's, or a warehouse's that has a row. The estate's root, the estate's own warehouse (which
has no row), a warehouse no row names and any other object keep their ``converge`` record; an ``identity`` record is left
alone; a ``converge`` record whose tuple the identity already recorded leaves one ``identity`` record, not two.

The database is the test's own, rebuilt at 0025; the rows are written there as the server's superuser, and then exactly
revision 0026 is applied.
"""

import psycopg

from tests.postgres_server import PostgresDatabase, PostgresServer


#: A namespace's FGA object is named by its uuid.
_NAMESPACE = "namespace:66901c70-b7a0-5fb5-986e-81c0df056025"

#: The records 0025's catalog left: (object, relation, grantee, source).
_AT_0025 = [
    ("project:acme", "admin", "user:ada", "converge"),
    ("warehouse:acme-wh", "reader", "role:analysts#assignee", "converge"),
    ("project:acme", "writer", "user:cy", "converge"),
    ("project:acme", "writer", "user:cy", "identity"),
    ("project:acme", "reader", "user:bo", "identity"),
    ("estate:rask", "admin", "user:root", "converge"),
    ("warehouse:lance_catalog", "owner", "user:root", "converge"),
    ("warehouse:acme", "reader", "user:dee", "converge"),
    (_NAMESPACE, "owner", "user:eve", "converge"),
]


def test_revision_0026_moves_only_a_tenants_converge_records_to_the_identity(postgres: PostgresServer, postgres_database: PostgresDatabase) -> None:
    postgres.database_at(postgres_database, "0025")
    with psycopg.connect(postgres_database.url, autocommit=True) as superuser:
        superuser.execute("INSERT INTO rask.projects (id) VALUES ('acme')")
        superuser.execute("INSERT INTO rask.warehouses (id, project, bucket) VALUES ('acme-wh', 'acme', 'acme-bucket')")
        with superuser.cursor() as cursor:
            cursor.executemany("INSERT INTO rask.declared_grants (object, relation, grantee, source) VALUES (%s, %s, %s, %s)", _AT_0025)

    postgres.migrate_to(postgres_database, "0026")

    with psycopg.connect(postgres_database.url) as superuser:
        rows = superuser.execute("SELECT object, relation, grantee, source FROM rask.declared_grants").fetchall()
    assert sorted(rows) == [
        ("estate:rask", "admin", "user:root", "converge"),
        (_NAMESPACE, "owner", "user:eve", "converge"),
        ("project:acme", "admin", "user:ada", "identity"),
        ("project:acme", "reader", "user:bo", "identity"),
        ("project:acme", "writer", "user:cy", "identity"),
        ("warehouse:acme", "reader", "user:dee", "converge"),
        ("warehouse:acme-wh", "reader", "role:analysts#assignee", "identity"),
        ("warehouse:lance_catalog", "owner", "user:root", "converge"),
    ]
