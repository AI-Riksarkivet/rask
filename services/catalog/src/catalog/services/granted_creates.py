"""Creates a row together with its grants: the grants are written before the commit, so no row stands without them.

A failed create takes its grants back, but never those of another create of the same id. Every create holds the id's lock
while it works, and grants are taken back only under that lock and while no row of the id stands.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.events_owed import OwedEvent
from catalog.services.row_locks import hold_key, waiting_at_most
from lakehouse.database import Database
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError


log = logging.getLogger(__name__)


class _OwesTheEvents[T, G](Protocol):
    """Writes the events of a created row, given the row and what its grants answered."""

    def __call__(self, session: AsyncSession, written: T, /, *, granted: G) -> Awaitable[list[OwedEvent | None]]: ...


async def create_with_grants[T, G](
    database: Database,
    *,
    key: str,
    write: Callable[[AsyncSession], Awaitable[tuple[T, bool]]],
    grant: Callable[[T], Awaitable[G]],
    stands: Callable[[AsyncSession], Awaitable[bool]],
    take_back: Callable[[], Awaitable[None]],
    owe: _OwesTheEvents[T, G],
) -> tuple[T, bool, G, list[OwedEvent | None]]:
    """Write a row, its grants and the events that announce them, in one transaction under the id's lock.

    Args:
        database: The catalog's database.
        key: The lock of the id being created.
        write: Writes the row, and answers it and whether it is new.
        grant: Writes the grants of the row.
        stands: Whether a row of the id stands.
        take_back: Revokes every grant on the object, or raises.
        owe: Writes the events, which commit with the row or not at all.

    Returns:
        The row, whether it is new, what `grant` answered, and the events owed.

    Raises:
        CommitOutcomeUnknownError: The commit's outcome is unknown. Nothing was taken back, since the row may stand.
        ConcurrentModificationError: Another write of the id held it past the wait; retry.
    """
    new, granted = False, False
    try:
        async with database.writing() as session, waiting_at_most(session, what=key):
            await hold_key(session, key)
            written, new = await write(session)
            if new:
                # Security: a create that stopped before its commit left its grants on the id, maybe for another project.
                await take_back()
            answered = await _granted(written, key=key, new=new, grant=grant, take_back=take_back)
            granted = True
            owed = await owe(session, written, granted=answered)
    except CommitOutcomeUnknownError:
        raise
    except Exception:
        if new and granted:
            await _take_back_unless_made(database, key=key, stands=stands, take_back=take_back)
        raise
    return written, new, answered, owed


async def _granted[T, G](written: T, *, key: str, new: bool, grant: Callable[[T], Awaitable[G]], take_back: Callable[[], Awaitable[None]]) -> G:
    """What `grant` answers for `written`. If it fails for a new row, its grants are taken back, and a failure of that is logged.

    The caller's transaction still holds the id, so a create waiting for it has no grants yet to lose.
    """
    try:
        return await grant(written)
    except Exception:
        if new:
            try:
                await take_back()
            except Exception as exc:  # noqa: BLE001 — the create's own failure is what the caller is told
                _log_not_taken_back(key, exc)
        raise


async def _take_back_unless_made(
    database: Database, *, key: str, stands: Callable[[AsyncSession], Awaitable[bool]], take_back: Callable[[], Awaitable[None]]
) -> None:
    """Take back a refused create's grants, unless a row of the id stands: then another create owns them.

    A failure is logged and not raised. The next create of the id revokes a grant left behind, or the drift repair does where
    it is switched on.
    """
    try:
        async with database.writing() as session, waiting_at_most(session, what=key):
            await hold_key(session, key)
            if not await stands(session):
                await take_back()
    except Exception as exc:  # noqa: BLE001 — the create's own failure is what the caller is told
        _log_not_taken_back(key, exc)


def _log_not_taken_back(key: str, exc: Exception) -> None:
    log.warning("seed_not_taken_back", extra={"object": key, "error": str(exc)[:300]})
