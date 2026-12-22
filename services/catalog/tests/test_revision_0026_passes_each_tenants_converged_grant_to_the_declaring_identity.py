"""Revision 0026 passes each grant the converge recorded on a tenant's object to the declaring identity.

A tenant's object is a project, or a warehouse that has a row. The estate's own warehouse has none.
"""

import psycopg

from tests.postgres_server import PostgresDatabase, PostgresServer


#: OpenFGA names a namespace by its uuid.
_NAMESPACE = "namespace:66901c70-b7a0-5fb5-986e-81c0df056025"

#: The records before the revision: object, relation, grantee, source.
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
