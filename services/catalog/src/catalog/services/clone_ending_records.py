"""The rows of `rask.clone_endings`, each naming the tags to release when a registered shallow clone ends.

A clone holds a tag on every table it reads from, so that its files are not cleaned up. A tag left behind after the clone is
gone would keep its source from ever being destroyed. So a door files an ending before it removes the clone and deletes the
ending last, and one that fails in between leaves it for the finish door to complete. A registration files an ending before
its first tag, for the same reason.

While an ending stands at a location no clone may be registered there: the new clone's tags would have the same names, and
finishing the ending would release them.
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

#: The `door` of an ending filed by a registration. The clone it names may never have been recorded.
REGISTRATION: Final = "register"


class EndingMark(BaseModel):
    """The request finishing an ending, and since when. Within the request lease no other may finish it."""

    token: str
    at: datetime


class EndingIntent(BaseModel):
    """What a door that ends the clone at `location` will release."""

    #: The clone's location, in the catalog's spelling.
    location: str
    #: The name the clone had when the door ended it.
    table: str
    #: The clone's uuid. `None` for a table that has none.
    uuid: str | None = None
    #: The root of each table the clone holds a tag on.
    sources: list[str] = Field(min_length=1)
    #: Whether the clone's base record goes too. It stays when the clone's bytes are left in place.
    forget_record: bool
    #: The door that filed it, for an operator to read.
    door: str

    def names(self, uuid: str | None, table: str) -> bool:
        """Whether the table with this `uuid` and name is the clone. The name counts only when the ending has no uuid."""
        return uuid == self.uuid if self.uuid is not None else (uuid is None and table == self.table)


class FiledEnding(EndingIntent):
    """An ending as its door filed it."""

    #: The request that filed it. With the location's digest it is the row's key.
    filing: str

    @property
    def digest(self) -> str:
        return digest_of(self.location)


class CloneEnding(FiledEnding):
    """An ending as the database holds it."""

    #: On the database's clock. The ending is its door's until the request lease has passed since.
    filed_at: datetime
    finishing: EndingMark | None = None


class EndingRead(BaseModel):
    """An ending, and the time on the database's clock when it was read."""

    ending: CloneEnding
    at: datetime


def digest_of(location: str) -> str:
    """The digest that keys the endings at `location`. Both spellings of a location give the same one."""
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
    """File `intent` for the request `filing`. It must be committed before the door removes anything."""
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
    """Every ending, oldest first."""
    found = await session.exec(select(Row).order_by(col(Row.filed_at), col(Row.digest), col(Row.filing)))
    return [_ending(row) for row in found.all()]


async def stands_at(session: AsyncSession, location: str) -> bool:
    """Whether an ending stands at `location`, in either spelling."""
    found = await session.exec(select(Row.filing).where(col(Row.digest) == digest_of(location)).limit(1))
    return found.first() is not None


async def read(session: AsyncSession, digest: str, filing: str) -> EndingRead | None:
    """The ending the request `filing` filed under `digest`, or `None` when there is none."""
    found = await session.exec(select(Row, func.clock_timestamp()).where(col(Row.digest) == digest, col(Row.filing) == filing))
    first = found.first()
    if first is None:
        return None
    row, at = first
    return EndingRead(ending=_ending(row), at=at)


async def take_over(session: AsyncSession, read_as: EndingRead, *, token: str) -> bool:
    """Take the ending for the request `token` to finish, and answer whether it did.

    It is taken only if nobody else took it since `read_as` was read. The caller checks first that the lease of the
    request that holds it has passed.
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
    """Delete `ending` once its tags are released, and answer whether it did. With `by`, only while that request holds it."""
    held = [] if by is None else [col(Row.finishing_by) == by]
    gone = await session.exec(delete(Row).where(col(Row.digest) == ending.digest, col(Row.filing) == ending.filing, *held).returning(col(Row.filing)))
    return gone.first() is not None
