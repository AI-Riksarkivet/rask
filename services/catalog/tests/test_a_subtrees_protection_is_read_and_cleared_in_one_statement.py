"""A cascade reads its subtree's protection, and a recoverable one clears it, in one statement of the catalog's database
however many objects the subtree holds (ADR 0230 §1).

A list bound one parameter per object stops at the protocol's ceiling of 65,535 parameters a statement (measured on the
development fixture's Postgres through psycopg: 65,536 uuids refused with "number of parameters must be between 0 and
65535", which the catalog answered as a database that did not answer), so the uuids are bound as one array, and a
subtree past that size is read and cleared like any other.

Against the catalog's own pool on a database of the test's own, the rows arranged and read back as its superuser.
"""

import asyncio
import uuid

import psycopg
import pytest

from catalog.services import protections
from tests import seeding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase


#: One object more than a statement can bind one parameter each for.
SUBTREE = [str(uuid.UUID(int=n)) for n in range(1, 65_537)]
#: The two objects of the subtree that are protected: the first and the last it lists.
ARMED = {SUBTREE[0], SUBTREE[-1]}


async def _read(uuids: list[str]) -> set[str]:
    async with opened_catalog_database() as database, database.reading() as session:
        return await protections.armed_among(session, uuids)


async def _clear(uuids: list[str]) -> None:
    async with opened_catalog_database() as database, database.writing() as session:
        await protections.clear(session, uuids)


@pytest.fixture
def armed(catalog_database: PostgresDatabase) -> PostgresDatabase:
    """The catalog's database holding the two protected objects of the subtree."""
    for each in ARMED:
        seeding.put_protection(catalog_database.url, each, kind="table", armed_by="dex~alice")
    return catalog_database


def _armed_now(database: PostgresDatabase) -> set[str]:
    with psycopg.connect(database.url, autocommit=True) as superuser:
        return {str(object_uuid) for (object_uuid,) in superuser.execute("SELECT object_uuid FROM rask.governed_objects WHERE protected")}


def test_a_subtree_past_the_parameter_ceiling_is_read_in_one_statement(armed: PostgresDatabase) -> None:
    with statements_naming("rask.governed_objects") as ran:
        answer = asyncio.run(_read(SUBTREE))

    assert (answer, _armed_now(armed), len(ran)) == (ARMED, ARMED, 1)


def test_a_subtree_past_the_parameter_ceiling_is_cleared_in_one_statement(armed: PostgresDatabase) -> None:
    with statements_naming("rask.governed_objects") as ran:
        asyncio.run(_clear(SUBTREE))

    assert (_armed_now(armed), len(ran)) == (set(), 1)
