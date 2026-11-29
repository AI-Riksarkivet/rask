"""How long a write waits on a row another transaction holds (ADR 0230 §10): a race is closed by a unique constraint or a
lock and a compare, and the loser waits for the winner's transaction to end. A write that holds its transaction across a
call to Lance or OpenFGA bounds that wait, so a slow winner answers the loser a conflict to retry rather than queueing it
behind."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

import psycopg
from lance_namespace import ConcurrentModificationError
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession


#: How long a statement of the block waits for a lock another transaction holds.
_LOCK_WAIT: Final = text("SET LOCAL lock_timeout = '10s'")
#: A lock named by a key, held until the transaction ends.
_KEY_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
#: The server's answer to a wait the lock timeout ended.
_LOCK_NOT_AVAILABLE: Final = "55P03"


@asynccontextmanager
async def waiting_at_most(session: AsyncSession, *, what: str) -> AsyncGenerator[None]:
    """Bound every lock wait of the block's statements on ``session``, the rest of its transaction included.

    Raises:
        ConcurrentModificationError: Another transaction held what ``what`` names past the wait; the write may be asked
            again.
    """
    await (await session.connection()).execute(_LOCK_WAIT)
    try:
        yield
    except sa_exc.OperationalError as exc:
        if isinstance(exc.orig, psycopg.Error) and exc.orig.sqlstate == _LOCK_NOT_AVAILABLE:
            raise ConcurrentModificationError(f"another write of {what} held it past the wait; retry") from exc
        raise


async def hold_key(session: AsyncSession, key: str) -> None:
    """Hold the lock named ``key`` until ``session``'s transaction ends, waiting for a transaction that holds it: every
    write that takes the lock of one key is ordered after the one before it."""
    await (await session.connection()).execute(_KEY_LOCK, {"key": key})
