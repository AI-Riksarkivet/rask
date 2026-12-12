"""A catalog starts against its own schema and against a newer one whose floor it knows, and refuses a schema behind its
own revision or ahead of it with a floor above its head, saying why in one line (ADR 0230 §11): behind, its code needs
what a pending revision makes; ahead past the floor, a newer release contracted what this image relies on. Maintenance's
init step (``catalog.schema wait``, as maintenance's base role) holds the same rule: it starts at the revision the
database holds, and refuses a schema ahead past the floor at once.

The database is the test's own, migrated as the release migrates it; each case stages the other side through the
server's superuser, as a release that never ran its migration, or a newer one that did, leaves it. The newer release's
revision and floor are ids this image does not carry, so the image judges them as an image at an older head judges a
schema its successors migrated: by its own chain alone.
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


#: A newer release's revision, the floor it records completed by each case: ids this image does not carry.
_NEWER_RELEASE: Final = "UPDATE rask.alembic_version SET version_num = '9999'; UPDATE rask.schema_floor SET serves_from = "
_BEHIND: Final = "the catalog's database schema is at revision none and this image needs 0033: the migration Job has not applied it"
_PAST_THE_FLOOR: Final = (
    "the catalog's database schema is at revision 9999, which this image does not know (its newest is 0033), and serves "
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
        pytest.param("catalog", _NEWER_RELEASE + "'0033'", "started", id="catalog-ahead-with-the-floor-at-its-head"),
        pytest.param("catalog", _NEWER_RELEASE + "'9998'", _PAST_THE_FLOOR, id="catalog-ahead-with-the-floor-above-its-head"),
        pytest.param("maintenance-init", "DROP SCHEMA rask CASCADE", _BEHIND, id="maintenance-init-behind"),
        pytest.param("maintenance-init", _NEWER_RELEASE + "'0033'", "started at 9999", id="maintenance-init-ahead-with-the-floor-at-its-head"),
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
        # Maintenance's own credential and base role, and a wait a schema still behind outlasts at once.
        request.getfixturevalue("maintenance_worker_database")
        monkeypatch.setenv("RASK_DATABASE_SCHEMA_WAIT_SECONDS", "0.1")

    assert (_start_the_catalog() if entry == "catalog" else _wait_for_the_schema()) == outcome


def _start_the_catalog() -> str:
    """``started`` once the catalog's start has run to its end and it has stopped again, or the line it refused with."""
    from catalog.main import app

    try:
        with TestClient(app):
            return "started"
    except SchemaMismatchError as refused:
        return str(refused)


def _wait_for_the_schema() -> str:
    """``started at <revision>`` when the init step returns, or the line it refused with."""
    try:
        return f"started at {asyncio.run(wait(SchemaSettings()))}"
    except SchemaMismatchError as refused:
        return str(refused)
