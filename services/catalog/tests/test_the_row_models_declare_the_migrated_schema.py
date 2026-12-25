"""The row models declare every column, key and index of the migrated schema.

A model that leaves one out still reads and writes, but a revision written from the models would drop what they omit.
The models are created in a schema beside the migrated one, and the server's description of both is compared.
"""

import importlib
import pkgutil
from typing import Final

import psycopg
from sqlalchemy import create_engine
from sqlmodel import SQLModel

import catalog
import lakehouse
import maintenance
from lakehouse.database import SCHEMA
from tests.postgres_server import PostgresDatabase


#: Where the models are created, beside the migrated schema.
_DECLARED: Final = "declared"

#: Every column, key, foreign key and index of a schema, as the server writes each. An index that belongs to a constraint
#: is left out, since the constraint is listed.
_SPELLED: Final = """
    SELECT c.relname, 'column ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
           || coalesce(' collate ' || nullif(a.attcollation, 0)::regcollation::text, '') || CASE WHEN a.attnotnull THEN ' not null' ELSE '' END
      FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
     WHERE c.relnamespace = %(schema)s::regnamespace AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped
    UNION ALL
    SELECT c.relname, pg_get_constraintdef(k.oid)
      FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
     WHERE k.connamespace = %(schema)s::regnamespace AND k.contype IN ('p', 'u', 'f')
    UNION ALL
    SELECT c.relname, pg_get_indexdef(i.indexrelid)
      FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
     WHERE c.relnamespace = %(schema)s::regnamespace
       AND NOT EXISTS (SELECT FROM pg_constraint k WHERE k.conindid = i.indexrelid AND k.contype IN ('p', 'u'))
"""


#: What no model declares and a later revision drops. It stays for now because the previous release's image writes it.
_AWAITING_ITS_DROP: Final = [("base_entries", 'column tag text collate "default"'), ("warehouses", "column is_primary boolean not null")]


def _spelled(database: PostgresDatabase, schema: str) -> dict[str, set[str]]:
    """What the server says of each table of `schema`, with the schema's name written as the migrated one's.

    The search path is empty so that the server writes every name with its schema.
    """
    tables: dict[str, set[str]] = {}
    with psycopg.connect(database.url, options="-c search_path=") as connection:
        for table, line in connection.execute(_SPELLED, {"schema": schema}).fetchall():
            tables.setdefault(table, set()).add(line.replace(f"{schema}.", f"{SCHEMA}."))
    return tables


def _import_every_model() -> None:
    """Import every module of the three packages, so every row model is registered. A revision imports only under Alembic."""
    for package in (catalog, lakehouse, maintenance):
        for module in pkgutil.walk_packages(package.__path__, f"{package.__name__}."):
            if not module.name.startswith("catalog.migrations"):
                importlib.import_module(module.name)


def test_the_row_models_declare_every_column_key_and_index_the_revisions_build(postgres_database: PostgresDatabase) -> None:
    _import_every_model()
    engine = create_engine("postgresql+psycopg://", creator=lambda: psycopg.connect(postgres_database.url))
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {_DECLARED}")
        SQLModel.metadata.create_all(connection.execution_options(schema_translate_map={SCHEMA: _DECLARED}))
    engine.dispose()

    declared, migrated = _spelled(postgres_database, _DECLARED), _spelled(postgres_database, SCHEMA)

    undeclared = sorted((table, line) for table in declared for line in migrated.get(table, set()) - declared[table])
    unbuilt = sorted((table, line) for table in declared for line in declared[table] - migrated.get(table, set()))
    assert (undeclared, unbuilt) == (_AWAITING_ITS_DROP, [])
