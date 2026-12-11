"""How long a write waits on a row another transaction holds (ADR 0230 §10): a race is closed by a unique constraint or a
lock and a compare, and the loser waits for the winner's transaction to end. A write that holds its transaction across a
call to Lance or OpenFGA bounds that wait, so a slow winner answers the loser a conflict to retry rather than queueing it
behind.

The same lock, named by a key, orders work outside the database across every replica (:func:`alone`): the creation of
the authorization store (:func:`store_creation`)."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final

import psycopg
from lance_namespace import ConcurrentModificationError
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.governed import fga_provision


#: How long a statement of the block waits for a lock another transaction holds.
_LOCK_WAIT: Final = text("SET LOCAL lock_timeout = '10s'")
#: A lock named by a key, held until the transaction ends.
_KEY_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
#: The server's answer to a wait the lock timeout ended.
_LOCK_NOT_AVAILABLE: Final = "55P03"
#: Separates the key of the lock a store's creation takes from every other key the catalog's database is asked for.
_STORE_CREATION: Final = "rask.openfga-store:"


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


@asynccontextmanager
async def alone(database: Database, key: str) -> AsyncGenerator[None]:
    """The block, run while this process holds the lock named ``key``, which no other session holds meanwhile: one
    read-only transaction on one pooled connection holds it, and a block another session runs under the key is waited
    for at most the lock wait. Meant for a block of a few calls, since its transaction stays open across them.

    Raises:
        ConcurrentModificationError: Another session held the key past the wait; the block did not run.
        ServiceUnavailableError: The catalog's database gave no connection in time or did not answer; the block did not
            run.
    """
    async with database.reading() as session, waiting_at_most(session, what=key):
        await hold_key(session, key)
        yield


class StoreCreationWaitedOutError(ConcurrentModificationError):
    """Another catalog replica held the creation of the authorization store past the lock wait: this boot ends, and the
    restart finds the store that replica created."""


def store_creation(database: Database) -> fga_provision.StoreCreationOrder:
    """The order every catalog replica creates the authorization store under: the lock of the store's name on the
    catalog's database, which every replica holds a pool on before it provisions, so two replicas booting at once against
    an OpenFGA with no store create one store between them.

    Raises:
        StoreCreationWaitedOutError: Another replica held the store's creation past the lock wait.
        ServiceUnavailableError: The catalog's database gave no connection in time or did not answer.
    """

    @asynccontextmanager
    async def ordered(name: str) -> AsyncGenerator[None]:
        try:
            async with alone(database, f"{_STORE_CREATION}{name}"):
                yield
        except ConcurrentModificationError as exc:
            raise StoreCreationWaitedOutError(
                f"another catalog replica is creating the authorization store {name!r} and held it past the lock wait; this boot "
                "ends, and its restart finds the store that replica created"
            ) from exc

    return ordered
