"""The rows of an estate's tables are read however many there are. A Postgres statement takes at most 65,535 parameters."""

import uuid
from functools import partial

import pytest

from lakehouse.database import Database
from lakehouse.records import table_rows
from tests import seeding
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase


#: More paths than one statement may carry parameters.
_ASKED = 70_000


def test_a_lookup_by_path_asks_for_more_paths_than_a_statement_carries_parameters(postgres_database: PostgresDatabase, catalog_pool: Database) -> None:
    table = str(uuid.uuid4())
    seeding.put_table(postgres_database.url, table, name="acme$db$t", location="s3://acme/t")
    held = table_rows.claimed_path("s3://acme/t")

    found = catalog_pool.read_blocking(partial(table_rows.at_keys, paths=[held, *(f"{held}/{n}" for n in range(_ASKED))]))

    assert {path: row.uuid for path, row in found.items()} == {held: table}


def test_every_table_is_read_a_page_at_a_time(postgres_database: PostgresDatabase, catalog_pool: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(table_rows, "TABLES_A_PAGE", 2, raising=False)
    tables = sorted(str(uuid.uuid4()) for _ in range(5))
    for n, table in enumerate(tables):
        seeding.put_table(postgres_database.url, table, name=f"acme$db$t{n}", location=f"s3://acme/t{n}")

    with statements_naming("rask.governed_objects") as ran:
        rows = catalog_pool.read_blocking(table_rows.every_table)

    assert ([row.uuid for row in rows], [statement.rows for statement in ran]) == (tables, [2, 2, 1])
