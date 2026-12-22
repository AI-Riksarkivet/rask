"""The record of the grants the declaring identity, the account that applies git's declaration, made through the API.

Each record says whether its request wrote the tuple or found it standing. A revoke takes back only what was written, so
a grant somebody else made outlives a declaration of the same grant.

A record is written before its tuple: a tuple with no record would outlive its declaration. A record with no tuple can
stay behind, when OpenFGA did not answer or the tuple was removed some other way, and the next reconcile writes that
tuple. No lock spans the two writes, and two requests of the identity may change one tuple at once, so each ends by
setting the record to what OpenFGA holds.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from lance_namespace import ServiceUnavailableError

from catalog.services import declaration
from catalog.services.declaration import IDENTITY, GrantTuple
from catalog.services.row_holds import GrantedTuple
from lakehouse.database import Database
from lakehouse.governed import fga_writes


__all__ = ["claimed", "granted_on", "is_recorded", "let_go", "recorded_first", "revoked", "taken_away", "wrote"]


def _grant(tup: fga_writes.ClientTuple) -> GrantTuple:
    return GrantTuple(user=tup.user, relation=tup.relation, object=tup.object)


async def _record(database: Database, tup: fga_writes.ClientTuple, *, written: bool = True) -> bool:
    async with database.writing() as session:
        return await declaration.record_grant(session, _grant(tup), source=IDENTITY, written=written)


async def _forget(database: Database, tup: fga_writes.ClientTuple) -> bool | None:
    async with database.writing() as session:
        return await declaration.forget_grant(session, _grant(tup), source=IDENTITY)


@asynccontextmanager
async def recorded_first(database: Database, granted: GrantedTuple) -> AsyncGenerator[None]:
    """Record the tuple as the identity's, run the block that writes it, and record it once more.

    The second record puts back one that a revoke running meanwhile dropped. A block that fails takes the first record
    back, unless OpenFGA holds the tuple after all. A block that raises `ServiceUnavailableError` leaves the record, since
    the tuple may have been written.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple a refused block left.
    """
    made = await _record(database, granted.tuple)
    try:
        yield
    except ServiceUnavailableError:
        raise
    except Exception:
        if made:
            await revoked(database, granted)
        raise
    await _record(database, granted.tuple)


async def claimed(database: Database, granted: GrantedTuple) -> None:
    """Record a tuple that already stood as asked for and not written; an earlier record of it is left as it is.

    The record is dropped again if the tuple has gone meanwhile.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if await _record(database, granted.tuple, written=False) and not await granted.held():
        await let_go(database, granted.tuple)


async def wrote(database: Database, tup: fga_writes.ClientTuple) -> bool | None:
    """Whether the identity wrote the tuple or found it standing, or `None` where it has no record of it."""
    async with database.reading() as session:
        return await declaration.identity_wrote(session, _grant(tup))


async def let_go(database: Database, tup: fga_writes.ClientTuple) -> None:
    """Drop the record of a tuple the identity found standing, and leave the tuple; a record of one it wrote stays."""
    async with database.writing() as session:
        await declaration.forget_found_grant(session, _grant(tup))


async def is_recorded(database: Database, tup: fga_writes.ClientTuple) -> bool:
    """Whether the identity has a record of `tup`, written or found."""
    async with database.reading() as session:
        return await declaration.is_recorded(session, _grant(tup), source=IDENTITY)


async def granted_on(database: Database, obj: str) -> dict[tuple[str, str], bool]:
    """Each user and relation on `obj` the identity has a record of, with whether it wrote the tuple."""
    async with database.reading() as session:
        return await declaration.identity_grants_on(session, obj)


async def revoked(database: Database, granted: GrantedTuple) -> None:
    """Drop the record of a revoked tuple, and put it back as it was if OpenFGA still holds the tuple.

    A grant of the identity's may have written the tuple again meanwhile. The record must be dropped before OpenFGA is
    asked: a grant that lands after the question makes its own record.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    had = await _forget(database, granted.tuple)
    if had is not None and await granted.held():
        await _record(database, granted.tuple, written=had)


async def taken_away(database: Database, granted: GrantedTuple) -> None:
    """Drop the record of a tuple somebody else revoked, so that the identity never takes back a later grant of it.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if await is_recorded(database, granted.tuple):
        await revoked(database, granted)
