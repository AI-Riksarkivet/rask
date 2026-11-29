"""A create's row and the grants that come with it, as one outcome (ADR 0230 §6, [[LH-617]]).

The grants are written before the commit, so no project or warehouse stands without them, and a new row's grants are
taken back when its create fails, without taking back the grants of another create of the same id. Every create of an
id takes the id's lock first, so creates of one id are ordered. A grant that fails is taken back while its transaction
still holds the id, before a create waiting on it has written anything; a commit the database refuses is taken back
under the id's lock, and only while no row of the id stands, so a create of the id that committed since keeps what it
wrote. After a commit whose outcome is unknown nothing is taken back, since the row may stand.
"""

import logging
from collections.abc import Awaitable, Callable

from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.events_owed import OwedEvent
from catalog.services.row_locks import hold_key, waiting_at_most
from lakehouse.database import Database
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError


log = logging.getLogger(__name__)


async def create_with_grants[T, G](  # noqa: PLR0913 — a create's four steps, each its caller's own
    database: Database,
    *,
    key: str,
    write: Callable[[AsyncSession], Awaitable[tuple[T, bool]]],
    grant: Callable[[T], Awaitable[G]],
    stands: Callable[[AsyncSession], Awaitable[bool]],
    take_back: Callable[[], Awaitable[None]],
    owe: Callable[[AsyncSession, T, G], Awaitable[list[OwedEvent | None]]],
) -> tuple[T, bool, G, list[OwedEvent | None]]:
    """Write a create's row with ``write``, then its grants with ``grant``, then what announces them with ``owe``, in one
    transaction under the id's lock ``key``; what ``write`` answered, whether its row is new, what ``grant`` answered,
    and the events owed, which commit with the row or not at all.

    ``write`` answers what it wrote and whether the row is new; ``stands`` says whether a row of the id stands;
    ``take_back`` revokes every grant on the object, as best effort.

    Raises:
        CommitOutcomeUnknownError: The commit's outcome is unknown; nothing was taken back.
        ConcurrentModificationError: Another write of the id held it past the wait; retry.
    """
    new, granted = False, False
    try:
        async with database.writing() as session, waiting_at_most(session, what=key):
            await hold_key(session, key)
            written, new = await write(session)
            answered = await _granted(written, new=new, grant=grant, take_back=take_back)
            granted = True
            owed = await owe(session, written, answered)
    except CommitOutcomeUnknownError:
        raise
    except Exception:
        if new and granted:
            await _take_back_unless_made(database, key=key, stands=stands, take_back=take_back)
        raise
    return written, new, answered, owed


async def _granted[T, G](written: T, *, new: bool, grant: Callable[[T], Awaitable[G]], take_back: Callable[[], Awaitable[None]]) -> G:
    """What ``grant`` answers for ``written``; a failing grant of a new row takes back what it wrote first, while the
    caller's transaction still holds the id, so no create waiting on the id has written anything to lose."""
    try:
        return await grant(written)
    except Exception:
        if new:
            await take_back()
        raise


async def _take_back_unless_made(
    database: Database, *, key: str, stands: Callable[[AsyncSession], Awaitable[bool]], take_back: Callable[[], Awaitable[None]]
) -> None:
    """Take back a refused create's grants under the id's lock ``key``, unless a row of the id stands: another create of
    the id committed since, and the grants are its own. Best effort, and never raised: the caller is answering the
    failure that brought it here, and a grant left behind names an object no row holds, which the drift repair revokes."""
    try:
        async with database.writing() as session, waiting_at_most(session, what=key):
            await hold_key(session, key)
            if not await stands(session):
                await take_back()
    except Exception as exc:  # noqa: BLE001 — the create's own failure is what the caller is told
        log.warning("seed_not_taken_back", extra={"object": key, "error": str(exc)[:300]})
