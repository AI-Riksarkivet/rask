"""The catalog's database, opened without the catalog's lifespan; the test takes the `catalog_database` fixture for it."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from catalog.core.config import DATABASE_APPLICATION_NAME
from lakehouse.database import Database, DatabaseSettings, open_database


@asynccontextmanager
async def opened_catalog_database() -> AsyncGenerator[Database]:
    """The catalog's pool, opened on the running loop and closed when the block ends."""
    database = open_database(DatabaseSettings(), application_name=DATABASE_APPLICATION_NAME)
    try:
        yield database
    finally:
        await database.dispose()


@asynccontextmanager
async def catalog_database_lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Open the catalog's database onto `app.state` for the app's life."""
    async with opened_catalog_database() as database:
        app.state.database = database
        yield
