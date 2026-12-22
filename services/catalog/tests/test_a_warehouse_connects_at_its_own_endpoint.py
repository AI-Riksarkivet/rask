"""A warehouse's own endpoint reaches the connection builder, and the builder tells an outage from an answer."""

import pytest

from catalog.core import namespace as namespace_module
from catalog.core.config import Settings
from tests import seeding
from tests.app_state import request_on
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase


@pytest.fixture
def settings() -> Settings:
    """An estate on https, so a warehouse on http differs from it in scheme too."""
    return catalog_settings(LANCE_S3_ENDPOINT="https://estate.example:9000", LANCE_REST_ROOT="s3://estate-root")


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", [pytest.param("http://tenant.store:9000", id="its-own"), pytest.param(None, id="the-estates")])
async def test_the_resolver_carries_the_rows_endpoint(settings: Settings, catalog_database: PostgresDatabase, endpoint: str | None) -> None:
    """A row that names no endpoint is reached at the estate's own."""
    from catalog.api import dependencies

    seeding.put_warehouse(catalog_database.url, {"id": "wh-1", "bucket": "tenant-bucket", "project": "acme", "endpoint": endpoint})

    async with opened_catalog_database() as database:
        resolved = await dependencies._resolve_warehouse_root(request_on(database=database), settings, "wh-1")

    assert resolved == dependencies.ServedWarehouse(root_uri="s3://tenant-bucket", endpoint=endpoint, project="acme")


def test_an_unreachable_store_is_503_naming_it_not_a_500() -> None:
    """A 500 would send whoever is on call to the catalog, which works. The store's name is in the exception for the log, and
    the caller never sees it: a 5xx detail is redacted. Nothing listens at the address used here."""
    from lance_namespace import ServiceUnavailableError

    dead = catalog_settings(LANCE_S3_ENDPOINT="http://127.0.0.1:1", LANCE_REST_ROOT="s3://estate-root")

    with pytest.raises(ServiceUnavailableError) as caught:
        namespace_module.build_namespace_for_root(dead, "s3://tenant-bucket")

    assert "http://127.0.0.1:1" in str(caught.value), f"the refusal does not name the store: {caught.value}"


def test_a_store_that_answers_is_not_an_outage(moto_url: str) -> None:
    """The bucket does not exist, which pylance reports as an IO error holding the store's 404. A 503 would tell an operator to
    wait for a store that is up."""
    from lance_namespace import ServiceUnavailableError

    store = catalog_settings(LANCE_S3_ENDPOINT=moto_url, LANCE_REST_ROOT="s3://estate-root")

    with pytest.raises(OSError, match="404 Not Found") as caught:
        namespace_module.build_namespace_for_root(store, "s3://no-such-bucket")

    assert not isinstance(caught.value, ServiceUnavailableError)
