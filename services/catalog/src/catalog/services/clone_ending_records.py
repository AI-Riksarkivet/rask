"""The end of a registered clone, a row of ``rask.clone_endings`` written before the clone goes and deleted once its holds
are released (ADR 0198 §1, ADR 0230 §1).

A registered shallow clone holds a tag on each source it reads through (:mod:`lakehouse.records.clone_sources`), named for
its location: Lance's shallow clone "relies on continued source retention, such as a source tag"
(``lance_docs/lance/format/table/blob.md``). Every door that ends the clone removes its ``__manifest`` row, then releases
those tags, then its own row; a store error on a source's tags, or a process dying, between the two would leave a tag
standing for good and the source undestroyable, since a re-issued call no longer finds the clone. So the door files an
ENDING first, naming the clone's location, its uuid, the source locations its tags stand on and whether its base record
goes with its bytes, and removes it last; a door whose native call failed leaves it, since no read tells it whether the
row it then finds is still the clone's. An ending a door did not remove is finished by the catalog's finish door, which
maintenance's hourly audit asks (``catalog.services.clone_endings``): what to release was decided by the door that ended
the clone, never guessed by a reader, so no finish can end a live clone's hold.

ONE ROW PER FILING, keyed by the location's digest (the one its claim and its tag are named by) and the filing request's
token. A finish TAKES THE ENDING OVER before it acts (:func:`take_over`): one statement that lands only on the ending as
the finish read it, so of two finishes at once one acts, and one that stopped part-way is taken over by the next once a
request's lease has passed. Typed columns and their CHECKs hold every row a reader can act on, so no ending a listing reads
can fail it.

AN ENDING STANDING AT A LOCATION refuses a registration there (``register_table``): the clone registered next would hold
tags of the same name, which a finish could then release. A registration files one too (:data:`REGISTRATION`), before its
first tag on a source and removed once it is admitted or undone, so tags a registration took and never recorded, its
process dying in between, are released by the same finish.
"""

import uuid
from datetime import datetime
from typing import Final

from pydantic import BaseModel, Field
from sqlalchemy import delete, func, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import CloneEndingRow as Row
from lakehouse.records.clone_sources import location_digest


__all__ = [
    "REGISTRATION",
    "CloneEnding",
    "EndingIntent",
    "EndingMark",
    "EndingRead",
    "FiledEnding",
    "digest_of",
    "file",
    "read",
    "remove",
    "standing",
    "stands_at",
    "take_over",
]

#: The door of an ending a registration filed before its first tag on a source: it names tags taken for a clone the
#: registration may never have recorded, where every other door's names the tags a recorded clone holds.
REGISTRATION: Final = "register"


class EndingMark(BaseModel):
    """A finish acting on the ending: while it is younger than a request's lease, another finish refuses."""

    token: str
    at: datetime


class EndingIntent(BaseModel):
    """What a door ending the clone at ``location`` decided to release."""

    #: The clone's location as the door read it, the catalog's spelling: what the claim, the base record and the tag
    #: name are keyed off.
    location: str
    #: The clone's canonical table id when the door ended it: the holder of the location's claim it releases.
    table: str
    #: The clone's uuid, as its row recorded it then; ``None`` for a table no uuid identifies ([[LH-534]]).
    uuid: str | None = None
    #: Each source table's root the clone's tags stand on, as the clone's base record names it (``derived_from``).
    sources: list[str] = Field(min_length=1)
    #: Whether the clone's base record goes with it (its bytes are destroyed), or stays for the bytes left in place.
    forget_record: bool
    #: The door that filed it, for an operator.
    door: str

    def names(self, uuid: str | None, table: str) -> bool:
        """Whether a row recording ``uuid`` for ``table`` is the clone this ending ends: by its uuid, or by its name
        where it records none."""
        return uuid == self.uuid if self.uuid is not None else (uuid is None and table == self.table)


class FiledEnding(EndingIntent):
    """What the door ending the clone at ``location`` will release, filed for request ``filing``: what the door holds
    until it removes it."""

    #: The filing request: its own door removes the ending, and the ending is addressed by it.
    filing: str

    @property
    def digest(self) -> str:
        return digest_of(self.location)


class CloneEnding(FiledEnding):
    """An ending as the database keeps it, not yet removed."""

    #: When it was filed, on the database's clock; a finish leaves it alone until a request's lease has passed since.
    filed_at: datetime
    finishing: EndingMark | None = None


class EndingRead(BaseModel):
    """An ending as one read found it, with the database's clock then."""

    ending: CloneEnding
    at: datetime


def digest_of(location: str) -> str:
    """The digest the endings of the clone at ``location``, in either spelling, are kept under: its tag's."""
    return location_digest(location)


def _ending(row: Row) -> CloneEnding:
    if row.filed_at is None:
        raise TypeError(f"the ending {row.digest}/{row.filing} was read without the time it was filed")
    finishing = EndingMark(token=row.finishing_by, at=row.finishing_since) if row.finishing_by is not None and row.finishing_since is not None else None
    return CloneEnding(
        location=row.location,
        table=row.holder,
        uuid=None if row.table_uuid is None else str(row.table_uuid),
        sources=list(row.sources),
        forget_record=row.forget_record,
        door=row.door,
        filing=row.filing,
        filed_at=row.filed_at,
        finishing=finishing,
    )


async def file(session: AsyncSession, intent: EndingIntent, *, filing: str) -> FiledEnding:
    """File ``intent`` for the request ``filing`` in ``session``'s transaction, before its door removes anything; filed at
    the database's clock."""
    session.add(
        Row(
            digest=digest_of(intent.location),
            filing=filing,
            location=intent.location,
            holder=intent.table,
            table_uuid=None if intent.uuid is None else uuid.UUID(intent.uuid),
            sources=intent.sources,
            forget_record=intent.forget_record,
            door=intent.door,
        )
    )
    await session.flush()
    return FiledEnding(**intent.model_dump(), filing=filing)


async def standing(session: AsyncSession) -> list[CloneEnding]:
    """Every ending standing, oldest first."""
    found = await session.exec(select(Row).order_by(col(Row.filed_at), col(Row.digest), col(Row.filing)))
    return [_ending(row) for row in found.all()]


async def stands_at(session: AsyncSession, location: str) -> bool:
    """Whether an ending stands at ``location``, in either spelling."""
    found = await session.exec(select(Row.filing).where(col(Row.digest) == digest_of(location)).limit(1))
    return found.first() is not None


async def read(session: AsyncSession, digest: str, filing: str) -> EndingRead | None:
    """The ending ``filing`` filed under ``digest``, with the database's clock; ``None`` when none stands."""
    found = await session.exec(select(Row, func.clock_timestamp()).where(col(Row.digest) == digest, col(Row.filing) == filing))
    first = found.first()
    if first is None:
        return None
    row, at = first
    return EndingRead(ending=_ending(row), at=at)


async def take_over(session: AsyncSession, read_as: EndingRead, *, token: str) -> bool:
    """Mark the ending ``read_as`` found as finished by request ``token`` from now; whether it was still as read.

    One statement, landing only where the ending is held by the finish that read found (or none), so of two finishes
    that read it at once one takes it.
    """
    ending = read_as.ending
    held_by = None if ending.finishing is None else ending.finishing.token
    taken = await session.exec(
        update(Row)
        .where(
            col(Row.digest) == ending.digest,
            col(Row.filing) == ending.filing,
            col(Row.finishing_by).is_not_distinct_from(held_by),
        )
        .values(finishing_by=token, finishing_since=func.clock_timestamp())
        .returning(col(Row.filing))
    )
    return taken.first() is not None


async def remove(session: AsyncSession, ending: FiledEnding, *, by: str | None = None) -> bool:
    """Remove ``ending``, its holds released, only while the finish ``by`` holds it where one is named; whether it was
    removed here."""
    held = [] if by is None else [col(Row.finishing_by) == by]
    gone = await session.exec(delete(Row).where(col(Row.digest) == ending.digest, col(Row.filing) == ending.filing, *held).returning(col(Row.filing)))
    return gone.first() is not None
