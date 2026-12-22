"""A blocking database read on the last free request thread still opens a new connection.

Opening one reads the credential files on a thread; taken from the request pool, that thread would be the one the read
itself holds, and it would wait for ever. The request pool here has one thread.
"""

from functools import partial

import anyio
import anyio.to_thread
from sqlalchemy import literal
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.postgres_fixtures import OpenedPool


async def _one(session: AsyncSession) -> int:
    return (await session.exec(select(literal(1)))).one()


async def _read_from_the_one_request_thread(opened: OpenedPool) -> int:
    limiter = anyio.to_thread.current_default_thread_limiter()
    tokens = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        with anyio.fail_after(20):
            # Abandoned on the deadline, so a read that waited on the thread it holds frees it and the test ends.
            return await anyio.to_thread.run_sync(partial(opened.database.read_blocking, _one), abandon_on_cancel=True)
    finally:
        limiter.total_tokens = tokens


def test_a_request_thread_opens_a_connection_while_the_request_pool_is_full(opened_maintenance_pool: OpenedPool) -> None:
    assert opened_maintenance_pool.loop.call(_read_from_the_one_request_thread, opened_maintenance_pool) == 1
