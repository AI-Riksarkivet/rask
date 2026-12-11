"""How long a write waits on a row another transaction holds (ADR 0230 §10): a race is closed by a unique constraint or a
lock and a compare, and the loser waits for the winner's transaction to end. A write that holds its transaction across a
call to Lance or OpenFGA bounds that wait, so a slow winner answers the loser a conflict to retry rather than queueing it
behind.

The same lock, named by a key, orders work outside the database across every replica (:func:`alone`): the authorization
store's one-at-a-time work, its creation and its tuple migrations (:func:`store_work`)."""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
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
#: Separates the keys of the authorization store's work from every other key the catalog's database is asked for. The
#: value is the lock's name on the database, so a replica of the release before and one of this release order each
#: other through a rollout.
_STORE_WORK: Final = "rask.openfga-store:"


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
    read-only transaction on one pooled connection holds it for the whole block, and a block another session runs under
    the key is waited for at most the lock wait (10 s). The block may be long (the store's tuple migrations, each
    paging the root's tuples and deleting in batches, run under one hold); it costs the pool one connection while it runs.

    The transaction sits idle while the block calls out (to OpenFGA, for the store's work), so the server's
    ``idle_in_transaction_session_timeout``, set on every session the catalog opens (300 s by default,
    ``RASK_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS``), bounds how long the key stays held: the block runs no
    statement on that session, so a block that runs longer loses the lock while it still runs. What the block does must be right
    without the lock all the same: the lock spares a second process the same work, and a block whose session the
    server ended is run again by the next holder.

    Only taking the lock is bounded and translated: an error the block raises leaves as it was raised.

    Raises:
        ConcurrentModificationError: Another session held the key past the wait; the block did not run.
        ServiceUnavailableError: The catalog's database gave no connection in time or did not answer; the block did not
            run.
    """
    async with database.reading() as session:
        async with waiting_at_most(session, what=key):
            await hold_key(session, key)
        yield


class StoreWorkWaitedOutError(ConcurrentModificationError):
    """Another catalog replica held the authorization store's work (its creation or its tuple migrations) past the lock
    wait: this boot ends, and the restart finds the store that replica created and the migrations it recorded."""


def store_work(database: Database) -> fga_provision.StoreWorkOrder:
    """The order every catalog replica does the authorization store's one-at-a-time work under: the lock of the key it is
    entered with (the store's name around its creation, its id around its tuple migrations) on the catalog's database,
    which every replica holds a pool on before it provisions. Two replicas booting at once against an OpenFGA with no
    store create one store between them, and one of them runs each migration while the other waits, at most the lock
    wait, then ends its boot (:class:`StoreWorkWaitedOutError`) and finds the work done when it starts again.

    Raises:
        StoreWorkWaitedOutError: Another replica held the key past the lock wait.
        ServiceUnavailableError: The catalog's database gave no connection in time or did not answer.
    """

    @asynccontextmanager
    async def ordered(key: str) -> AsyncGenerator[None]:
        async with AsyncExitStack() as held:
            # Only the lock's taking is a wait to relabel: a conflict the work itself raises leaves as it was raised.
            try:
                await held.enter_async_context(alone(database, f"{_STORE_WORK}{key}"))
            except ConcurrentModificationError as exc:
                raise StoreWorkWaitedOutError(
                    f"another catalog replica held the authorization store {key!r} (its creation or its tuple migrations) past "
                    "the lock wait; this boot ends, and its restart finds what that replica made"
                ) from exc
            yield

    return ordered
