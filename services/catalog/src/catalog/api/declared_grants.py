"""The rungs the declaring identity hands out at the grant doors, and its record of them (ADR 0235 §8, [[XC-234]]).

The account that reconciles the grants git declares writes them through the catalog's own grant doors. Every rung it
asks for is recorded as its own in ``rask.declared_grants``, so the declared-grants read lists it and the identity,
which compares that list with its declaration, does not ask for it again on every reconcile. The record says whether
its grant wrote the tuple (``written``) or found it standing, granted at a door (:func:`claimed`). Its revoke takes
back only a tuple it wrote: of one it found, it drops the record and leaves the tuple (:func:`let_go`), so a grant
made at a door outlives every declaration of the same shape, as deleting a grant resource revokes the grant it wrote
and no other. A rung it found that is taken away and that its next ask writes is recorded as written from then on.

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


async def claimed(database: Database, granted: GrantedTuple) -> None:
    """Record a tuple the store already held as one the declaring identity asked for and did not write (``written``
    false), since git declares it; a record it already holds is left as it stands. A record this call made is dropped
    again where the tuple went between the read that found it and the record.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if await _record(database, granted.tuple, written=False) and not await granted.held():
        await let_go(database, granted.tuple)


async def wrote(database: Database, tup: fga_writes.ClientTuple) -> bool | None:
    """Whether the declaring identity wrote the tuple it recorded (``True``) or found it standing (``False``); ``None``
    where it recorded none, and so has nothing to take back."""
    async with database.reading() as session:
        return await declaration.identity_wrote(session, _grant(tup))


async def let_go(database: Database, tup: fga_writes.ClientTuple) -> None:
    """Drop the declaring identity's record of a tuple it found standing, and leave the tuple: the rung is a door's, and
    its declaration's going revokes nothing. A record of a tuple it wrote stays."""
    async with database.writing() as session:
        await declaration.forget_found_grant(session, _grant(tup))


async def is_recorded(database: Database, tup: fga_writes.ClientTuple) -> bool:
    """Whether the declaring identity recorded ``tup`` as its own, and so may take it back."""
    async with database.reading() as session:
        return await declaration.is_recorded(session, _grant(tup), source=IDENTITY)


async def granted_on(database: Database, obj: str) -> dict[tuple[str, str], bool]:
    """Each ``(user, relation)`` on ``obj`` the declaring identity recorded as its own, with whether it wrote the tuple."""
    async with database.reading() as session:
        return await declaration.identity_grants_on(session, obj)


async def revoked(database: Database, granted: GrantedTuple) -> None:
    """Drop the record of the tuple, and record it again, as it was, where the store holds it after that: a grant of the
    identity's wrote it meanwhile. In that order a write that lands before the read is seen, and one that lands after
    it is followed by its own grant's record. The record comes back with the ``written`` it had, read by the delete
    itself, so a rung the identity found at a door never becomes one it wrote by a race; where there was no record,
    none is made, since a tuple standing then is somebody else's.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    had = await _forget(database, granted.tuple)
    if had is not None and await granted.held():
        await _record(database, granted.tuple, written=had)


async def taken_away(database: Database, granted: GrantedTuple) -> None:
    """Drop the identity's record of a tuple somebody else revoked at a grant door: the rung is no longer git's doing,
    so one granted again at a door is not the identity's to take back. A tuple nobody recorded costs one read.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer whether it holds the tuple.
    """
    if await is_recorded(database, granted.tuple):
        await revoked(database, granted)
