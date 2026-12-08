"""The rungs the declaring identity hands out at the grant doors, and its record of them (ADR 0235 §8, [[XC-234]]).

The account that reconciles the grants git declares writes them through the catalog's own grant doors. A rung it
grants that the store lacked is recorded as its own in ``rask.declared_grants``; one the store already held is
somebody's grant at a door and is left as it is, unrecorded. Its revoke takes back only a rung it recorded, so a grant
made at a door survives a declaration of the same shape coming and going.

The record is written before the tuple, as the catalog's own converge writes its record: a tuple written and never
recorded would outlive its declaration, with nothing left to take it back. What that order leaves is a record with no
tuple. That is left where the store did not answer the write, where a revoke of the identity's deleted the tuple
between a grant's write and the grant's last record, and where the tuple was removed by a path that is no grant door
(the raw tuple door, a principal's offboarding). It names a rung the next reconcile writes; until then, the same rung
granted at a door reads as git's. A revoke at a grant door by anybody else drops the record with the tuple
(:func:`taken_away`), so a rung taken away and granted again at a door is the door's.

Two of the identity's own requests may change one tuple at once (a reconcile retried while its first try still runs),
and no lock spans the store's write. So each ends by setting the record to what the store shows: a grant records again
after its write, and a refused grant and a revoke each drop the record first and record again where the tuple stands
after that. Whichever request ends last, a tuple the identity wrote keeps its record. A revoke or a refused grant
that finds the tuple standing cannot tell the identity's own grant from one made at a door in that moment, and records
either.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from lance_namespace import ServiceUnavailableError

from catalog.services import declaration
from catalog.services.declaration import IDENTITY, GrantTuple
from catalog.services.row_holds import GrantedTuple
from lakehouse.database import Database
from lakehouse.governed import fga_writes


__all__ = ["granted_on", "is_recorded", "recorded_first", "revoked", "taken_away"]


def _grant(tup: fga_writes.ClientTuple) -> GrantTuple:
    return GrantTuple(user=tup.user, relation=tup.relation, object=tup.object)


async def _record(database: Database, tup: fga_writes.ClientTuple) -> bool:
    async with database.writing() as session:
        return await declaration.record_grant(session, _grant(tup), source=IDENTITY)


async def _forget(database: Database, tup: fga_writes.ClientTuple) -> None:
    async with database.writing() as session:
        await declaration.forget_grant(session, _grant(tup), source=IDENTITY)


@asynccontextmanager
async def recorded_first(database: Database, granted: GrantedTuple) -> AsyncGenerator[None]:
    """Record the tuple as the declaring identity's, then run the block that writes it, and record it again once the
    block has: a revoke of the identity's that ran meanwhile may have dropped the record of a tuple that now stands.

    A block that refuses the write drops the record this call made, then records again where the store holds the
    tuple, which another grant of the identity's, or one made at a door in that moment, wrote under it. One the store
    did not answer leaves the record, since the tuple may stand.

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


async def is_recorded(database: Database, tup: fga_writes.ClientTuple) -> bool:
    """Whether the declaring identity recorded ``tup`` as its own, and so may take it back."""
    async with database.reading() as session:
        return await declaration.is_recorded(session, _grant(tup), source=IDENTITY)


async def granted_on(database: Database, obj: str) -> set[tuple[str, str]]:
    """Each ``(user, relation)`` on ``obj`` the declaring identity recorded as its own."""
    async with database.reading() as session:
        return await declaration.identity_grants_on(session, obj)


async def revoked(database: Database, granted: GrantedTuple) -> None:
    """Drop the record of the tuple, and record it again where the store holds it after that: a grant of the
    identity's wrote it meanwhile. In that order a write that lands before the read is seen, and one that lands after
    it is followed by its own grant's record.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    await _forget(database, granted.tuple)
    if await granted.held():
        await _record(database, granted.tuple)


async def taken_away(database: Database, granted: GrantedTuple) -> None:
    """Drop the identity's record of a tuple somebody else revoked at a grant door: the rung is no longer git's doing,
    so one granted again at a door is not the identity's to take back. A tuple nobody recorded costs one read.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if await is_recorded(database, granted.tuple):
        await revoked(database, granted)
