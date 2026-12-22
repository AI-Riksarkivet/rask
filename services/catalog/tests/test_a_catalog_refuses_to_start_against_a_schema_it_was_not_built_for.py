"""A catalog pod refuses to start against a database schema its code is not right for, and says why in one line.

A schema may be ahead of the image. It records a floor, the oldest image revision it still serves, and the image starts
when it knows that floor. Maintenance's init step (`catalog.schema wait`) keeps the same rule.
"""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Final, Literal, LiteralString

import psycopg
import pytest
from fastapi.testclient import TestClient

from catalog.core.schema import SchemaMismatchError, SchemaSettings, wait
from tests.postgres_server import PostgresDatabase


#: Makes the schema a newer release's, at a revision this image does not know. Each case adds the floor.
_NEWER_RELEASE: Final = "UPDATE rask.alembic_version SET version_num = '9999'; UPDATE rask.schema_floor SET serves_from = "
_BEHIND: Final = "the catalog's database schema is at revision none and this image needs 0046: the migration Job has not applied it"
_PAST_THE_FLOOR: Final = (
    "the catalog's database schema is at revision 9999, which this image does not know (its newest is 0046), and serves "
    "images from revision 9998 on: a newer release migrated this database past what this image is right for; run a "
    "release at least as new as that revision"
)

type Entry = Literal["catalog", "maintenance-init"]


@pytest.fixture
def catalog_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """What a catalog app needs beside its database, on a local root."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    ("entry", "staging", "outcome"),
    [
        pytest.param("catalog", "DROP SCHEMA rask CASCADE", _BEHIND, id="catalog-behind"),
        pytest.param("catalog", _NEWER_RELEASE + "'0046'", "started", id="catalog-ahead-with-the-floor-at-its-head"),
        pytest.param("catalog", _NEWER_RELEASE + "'9998'", _PAST_THE_FLOOR, id="catalog-ahead-with-the-floor-above-its-head"),
        pytest.param("maintenance-init", "DROP SCHEMA rask CASCADE", _BEHIND, id="maintenance-init-behind"),
        pytest.param("maintenance-init", _NEWER_RELEASE + "'0046'", "started at 9999", id="maintenance-init-ahead-with-the-floor-at-its-head"),
        pytest.param("maintenance-init", _NEWER_RELEASE + "'9998'", _PAST_THE_FLOOR, id="maintenance-init-ahead-with-the-floor-above-its-head"),
    ],
)
def test_a_catalog_starts_only_against_a_schema_it_is_right_for(
    catalog_database: PostgresDatabase,
    catalog_env: None,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    entry: Entry,
    staging: LiteralString,
    outcome: str,
) -> None:
    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute(staging)
    if entry == "maintenance-init":
        # The step waits for a schema that is behind, so the wait is cut short.
        request.getfixturevalue("maintenance_worker_database")
        monkeypatch.setenv("RASK_DATABASE_SCHEMA_WAIT_SECONDS", "0.1")

    assert (_start_the_catalog() if entry == "catalog" else _wait_for_the_schema()) == outcome


def _start_the_catalog() -> str:
    """`started` when the catalog came up, or the line it refused with."""
    from catalog.main import app

    try:
        with TestClient(app):
            return "started"
    except SchemaMismatchError as refused:
        return str(refused)


def _wait_for_the_schema() -> str:
    """`started at <revision>` when the init step returns, or the line it refused with."""
    try:
        return f"started at {asyncio.run(wait(SchemaSettings()))}"
    except SchemaMismatchError as refused:
        return str(refused)
