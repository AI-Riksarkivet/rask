"""Bounded waits for database locks, and locks named by a key that order work across the catalog's replicas.

A write that holds its transaction across a call to Lance or OpenFGA bounds how long others wait for it, so they get a
conflict to retry and do not queue behind it.
"""

from collections.abc import AsyncGenerator, Collection
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Final

import psycopg
from lance_namespace import ConcurrentModificationError
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import Database
from lakehouse.governed import fga_provision


_LOCK_WAIT: Final = text("SET LOCAL lock_timeout = '10s'")
#: Held until the transaction ends.
_KEY_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_SHARED_KEY_LOCKS: Final = text("SELECT pg_advisory_xact_lock_shared(hashtextextended(key, 0)) FROM unnest(CAST(:keys AS text[])) AS key")
#: The SQLSTATE of a wait that `lock_timeout` ended.
_LOCK_NOT_AVAILABLE: Final = "55P03"
#: Keeps the keys of the authorization store's work apart from the database's other lock keys. Changing it would let an old
#: and a new replica work at once during a rollout.
_STORE_WORK: Final = "rask.openfga-store:"


@asynccontextmanager
async def waiting_at_most(session: AsyncSession, *, what: str) -> AsyncGenerator[None]:
    """Bound each lock wait on `session` to 10 s, from here to the end of its transaction.

    Raises:
        ConcurrentModificationError: Another transaction held `what` past the wait. The write may be retried.
    """
    await (await session.connection()).execute(_LOCK_WAIT)
    try:
        yield
    except sa_exc.OperationalError as exc:
        if isinstance(exc.orig, psycopg.Error) and exc.orig.sqlstate == _LOCK_NOT_AVAILABLE:
            raise ConcurrentModificationError(f"another write of {what} held it past the wait; retry") from exc
        raise


async def hold_key(session: AsyncSession, key: str) -> None:
    """Take the lock named `key`, waiting for whoever holds it, and keep it until `session`'s transaction ends."""
    await (await session.connection()).execute(_KEY_LOCK, {"key": key})


async def share_keys(session: AsyncSession, keys: Collection[str]) -> None:
    """Take the locks named `keys` together with others who share them, and keep them until `session`'s transaction ends.

    It waits for whoever holds one of them through `hold_key`, which in turn waits for everybody who shares it.
    """
    await (await session.connection()).execute(_SHARED_KEY_LOCKS, {"keys": sorted(keys)})


@asynccontextmanager
async def alone(database: Database, key: str) -> AsyncGenerator[None]:
    """Run the block while holding the lock named `key`, waiting at most 10 s to take it.

    The block keeps one pooled connection, whose transaction sits idle. Past the server's
    `idle_in_transaction_session_timeout` (300 s by default, `RASK_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`) the server
    ends that session and the lock is lost while the block still runs. The block must therefore be correct without the lock,
    which only spares a second process the same work.

    Raises:
        ConcurrentModificationError: Another session held the key past the wait. The block did not run.
        ServiceUnavailableError: The database gave no connection in time or did not answer. The block did not run.
    """
    async with database.reading() as session:
        async with waiting_at_most(session, what=key):
            await hold_key(session, key)
        yield


class StoreWorkWaitedOutError(ConcurrentModificationError):
    """Another replica held the authorization store's work past the lock wait. The boot ends, and a restart finds it done."""


def store_work(database: Database) -> fga_provision.StoreWorkOrder:
    """The lock that lets one replica at a time create the authorization store or migrate its tuples.

    Without it, two replicas booting against an empty OpenFGA would each create a store.

    Raises:
        StoreWorkWaitedOutError: Another replica held the key past the lock wait.
        ServiceUnavailableError: The database gave no connection in time or did not answer.
    """

    @asynccontextmanager
    async def ordered(key: str) -> AsyncGenerator[None]:
        async with AsyncExitStack() as held:
            # Only the wait for the lock is relabelled: a conflict the work raises leaves as it is.
            try:
                await held.enter_async_context(alone(database, f"{_STORE_WORK}{key}"))
            except ConcurrentModificationError as exc:
                raise StoreWorkWaitedOutError(
                    f"another catalog replica held the authorization store {key!r} (its creation or its tuple migrations) past "
                    "the lock wait; this boot ends, and its restart finds what that replica made"
                ) from exc
            yield

    return ordered
