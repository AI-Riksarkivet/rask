"""A table's row claims its location: no table holds a location equal to, containing or beneath another's, data directories
included, whether the claims come in turn or at once."""

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from catalog.core.config import DATABASE_APPLICATION_NAME
from catalog.services import table_rows
from lakehouse.database import SCHEMA, Database
from lakehouse.records.table_rows import TableRow
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.database_credentials import IssuedCredential
from tests.postgres_fixtures import OpenedPool, opened_pool
from tests.postgres_server import ROLES, PostgresDatabase, PostgresServer


async def _claim(location: str, *, directories: tuple[str, ...] = (), database: Database) -> TableRow:
    table = str(uuid.uuid4())
    async with database.writing() as session:
        return await table_rows.claim(
            session, location, table_uuid=table, name=f"wh$ns${table}", laid_out=False, step="register", by=f"request-{table}", directories=directories
        )


def _claimed_on(pool: OpenedPool, location: str) -> TableRow:
    return pool.run(_claim, location)


@pytest.fixture
def two_pools(
    postgres: PostgresServer, postgres_database: PostgresDatabase, catalog_credential: IssuedCredential, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[OpenedPool, OpenedPool]]:
    with (
        opened_pool(
            postgres, postgres_database, tmp_path_factory.mktemp("first"), catalog_credential, role=ROLES.catalog, application_name=DATABASE_APPLICATION_NAME
        ) as first,
        opened_pool(
            postgres, postgres_database, tmp_path_factory.mktemp("second"), catalog_credential, role=ROLES.catalog, application_name=DATABASE_APPLICATION_NAME
        ) as second,
    ):
        yield first, second


@pytest.mark.parametrize(
    ("held", "asked", "refused"),
    [
        pytest.param(("s3://lake/wh/a",), "s3://lake/wh/a/", True, id="the-same-location-in-another-spelling"),
        pytest.param(("s3://lake/wh/a",), "s3://lake/wh", True, id="a-location-containing-a-table"),
        pytest.param(("s3://lake/wh/a",), "s3://lake/wh/a/b%2Fc", True, id="a-location-beneath-a-table"),
        pytest.param(("s3://lake/wh/a",), "s3://lake/wh/ab", False, id="a-sibling-whose-name-the-table-prefixes"),
        pytest.param(("s3://lake/wh/a", "s3://lake/data/x"), "s3://lake/data/x/y", True, id="a-location-beneath-a-data-directory"),
        pytest.param(("s3://lake/wh/a",), "s3://lake/wh/b%25", False, id="a-percent-is-part-of-a-name"),
    ],
)
def test_a_claim_is_refused_where_its_location_overlaps_another_tables(
    two_pools: tuple[OpenedPool, OpenedPool], held: tuple[str, ...], asked: str, refused: bool
) -> None:
    first, _ = two_pools
    first.run(_claim, held[0], directories=held[1:])

    if refused:
        with pytest.raises(table_rows.LocationHeldError):
            first.run(_claim, asked)
    else:
        assert first.run(_claim, asked).path == asked.removeprefix("s3://").replace("%25", "%")


def test_a_refused_claim_names_the_directory_that_overlaps(two_pools: tuple[OpenedPool, OpenedPool]) -> None:
    first, _ = two_pools
    first.run(_claim, "s3://lake/wh/a", directories=("s3://lake/data/x",))
    adding = first.run(_claim, "s3://lake/wh/b")

    async def _add(*directories: str, database: Database) -> None:
        async with database.writing() as session:
            await table_rows.add_directories(session, adding.uuid, directories)

    with pytest.raises(table_rows.LocationHeldError) as added:
        first.run(_add, "s3://lake/data/f", "s3://lake/data/x")
    with pytest.raises(table_rows.LocationHeldError) as claimed:
        first.run(_claim, "s3://lake/wh/c", directories=("s3://lake/data/f", "s3://lake/data/x"))

    assert (added.value.path, claimed.value.path) == ("lake/data/x", "lake/data/x")


def test_two_claims_at_overlapping_locations_at_once_hold_one_and_refuse_the_other(
    two_pools: tuple[OpenedPool, OpenedPool], postgres_database: PostgresDatabase
) -> None:
    first, second = two_pools
    with psycopg.connect(postgres_database.url) as holder:
        # Both claims reach their write while the table is held, so each has judged what it saw before either commits.
        holder.execute(f"LOCK TABLE {SCHEMA}.governed_objects IN SHARE MODE")
        with ThreadPoolExecutor(2) as threads:
            outer = threads.submit(first.run, _claim, "s3://lake/wh/a")
            inner = threads.submit(second.run, _claim, "s3://lake/wh/a/b")
            until_waiting_on_a_lock(postgres_database, 2)
            holder.commit()
            answers = sorted("held" if future.exception() is None else type(future.exception()).__name__ for future in (outer, inner))

    assert answers == ["LocationHeldError", "held"]


def test_two_claims_in_one_bucket_that_do_not_overlap_do_not_wait_for_each_other(
    two_pools: tuple[OpenedPool, OpenedPool], postgres_database: PostgresDatabase
) -> None:
    """Two claims lock their common ancestors in shared mode, so neither waits on the other's lock of the bucket."""
    first, second = two_pools
    with psycopg.connect(postgres_database.url) as holder:
        holder.execute(f"LOCK TABLE {SCHEMA}.governed_objects IN SHARE MODE")
        with ThreadPoolExecutor(2) as threads:
            claims = [threads.submit(_claimed_on, pool, f"s3://lake/wh/{name}") for pool, name in ((first, "a"), (second, "b"))]
            until_waiting_on_a_lock(postgres_database, 2, event="relation")
            holder.commit()
            held = [future.result().path for future in claims]

    assert held == ["lake/wh/a", "lake/wh/b"]
