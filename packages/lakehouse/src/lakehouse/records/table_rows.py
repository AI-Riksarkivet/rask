"""Which table holds a location, read from the tables' rows in the catalog's database (``rask.governed_objects``,
``rask.data_directories``; ADR 0230 §1).

THE ``dir`` BACKEND KEEPS NO LOCATION EXCLUSIVE. Its ``__manifest`` arbitrates only the ADD of an ``object_id``
(``lance_docs/ns_catalog/catalog/dir/index.md`` § Manifest Table Commits), so a second id registered at a location
another id holds commits, and two deregisters of one id both succeed. A table's row is therefore its claim: the path its
location decodes to (:func:`lakehouse.lancekit.base_refs.decoded_path`, so the catalog's percent-encoded spelling and the
decoded directory are one path), which no other table's row may equal, contain or lie beneath, and the uuid the catalog
minted when a door brought the table into being. A data directory a table writes outside its own location is a row of
``rask.data_directories`` held by the table's uuid, under the same exclusivity, and goes with the table's row.

A row stands from the door that makes its table until the table's ending: a table in the trash, or one whose bytes wait
for the purge, keeps its row, so its location stays claimed. The catalog writes the rows at its doors
(``catalog.services.table_rows``); this module is what the catalog and maintenance read.
"""

import uuid as uuids
from collections.abc import Collection, Sequence

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Column, ForeignKey, Text, Uuid, any_, literal
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records.governed_objects import GovernedObjectRow, OwedStep


__all__ = [
    "DataDirectoryRow",
    "TableRow",
    "at_keys",
    "at_path",
    "claimed_path",
    "directories_of",
    "directory_holder",
    "every_table",
    "of_uuid",
    "of_uuids",
    "table_row",
]


class DataDirectoryRow(SQLModel, table=True):
    """A data directory a table holds outside its own location, shaped as revision 0015 creates it."""

    __tablename__ = "data_directories"
    __table_args__ = ({"schema": SCHEMA},)

    #: Decoded, with no trailing slash, as a table's ``claimed_path``.
    path: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    object_uuid: uuids.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), nullable=False))


class TableRow(BaseModel):
    """One table's row as a read found it: the location it holds and the name it is held under."""

    model_config = ConfigDict(frozen=True)

    uuid: str
    #: The canonical id ``__manifest`` holds the table under; its last while the table is in the trash.
    name: str
    #: The decoded path of its location, with no trailing slash.
    path: str
    #: Whether the catalog chose the directory, or a registrar brought it.
    catalog_laid_out: bool
    #: Moved by every change of the table the location is held for; equal on two reads means the same table, unchanged.
    revision: int
    #: In the trash (or, with :attr:`residue`, destroyed and waiting for the purge).
    dropped: bool
    residue: bool
    owed_step: OwedStep | None
    owed_by: str | None

    @property
    def segments(self) -> list[str]:
        """The name's segments, so a caller can describe the table without knowing the delimiter."""
        return self.name.split(CATALOG_DELIMITER)


def claimed_path(location: str) -> str:
    """The path ``location`` decodes to, in either spelling: what a claim on it is keyed by."""
    return decoded_path(location)


def table_row(row: GovernedObjectRow) -> TableRow:
    """The read of a table's ``row``.

    Raises:
        TypeError: ``row`` is a namespace's, which holds no claim.
    """
    if row.claimed_path is None or row.name is None or row.catalog_laid_out is None:
        raise TypeError(f"the row of {row.kind} {row.object_uuid} holds no location claim")
    return TableRow(
        uuid=str(row.object_uuid),
        name=row.name,
        path=row.claimed_path,
        catalog_laid_out=row.catalog_laid_out,
        revision=row.revision,
        dropped=row.dropped_at is not None,
        residue=row.residue,
        owed_step=row.owed_step,
        owed_by=row.owed_by,
    )


async def at_path(session: AsyncSession, location: str) -> TableRow | None:
    """The row of the table holding exactly ``location``, or ``None`` when no table holds it."""
    return (await at_keys(session, [claimed_path(location)])).get(claimed_path(location))


async def at_keys(session: AsyncSession, paths: Collection[str]) -> dict[str, TableRow]:
    """The row of each table holding one of ``paths``, by its path: decoded paths, as a row keeps them, which are never
    decoded again (a ``%`` in one is a character of the directory's name). One statement whatever their number."""
    if not paths:
        return {}
    found = await session.exec(select(GovernedObjectRow).where(col(GovernedObjectRow.claimed_path).in_(list(paths))))
    return {row.path: row for row in map(table_row, found.all())}


async def of_uuid(session: AsyncSession, table_uuid: str) -> TableRow | None:
    """The row of the table ``table_uuid`` names, or ``None`` when it has none: it ended, or no door made it."""
    try:
        key = uuids.UUID(table_uuid)
    except ValueError:
        return None
    row = await session.get(GovernedObjectRow, key)
    return table_row(row) if row is not None and row.kind == "table" else None


async def of_uuids(session: AsyncSession, table_uuids: Collection[str]) -> dict[str, TableRow]:
    """The row of each table ``table_uuids`` names that has one, by uuid; one statement however many are asked."""
    keys = {uuids.UUID(each) for each in table_uuids if _is_uuid(each)}
    if not keys:
        return {}
    found = await session.exec(
        select(GovernedObjectRow).where(col(GovernedObjectRow.object_uuid) == any_(literal(sorted(keys), ARRAY(Uuid))), col(GovernedObjectRow.kind) == "table")
    )
    return {str(row.object_uuid): table_row(row) for row in found.all()}


def _is_uuid(value: str) -> bool:
    try:
        uuids.UUID(value)
    except ValueError:
        return False
    return True


async def every_table(session: AsyncSession) -> list[TableRow]:
    """Every table's row, in the trash or not."""
    found = await session.exec(select(GovernedObjectRow).where(col(GovernedObjectRow.kind) == "table").order_by(col(GovernedObjectRow.object_uuid)))
    return [table_row(row) for row in found.all()]


async def directory_holder(session: AsyncSession, directory: str) -> str | None:
    """The uuid of the table holding the data directory ``directory``, or ``None`` when none holds it."""
    found = await session.exec(select(DataDirectoryRow.object_uuid).where(col(DataDirectoryRow.path) == claimed_path(directory)))
    held = found.first()
    return str(held) if held is not None else None


async def directories_of(session: AsyncSession, table_uuid: str) -> Sequence[str]:
    """The data directories the table ``table_uuid`` holds outside its own location, decoded, in path order."""
    try:
        key = uuids.UUID(table_uuid)
    except ValueError:
        return []
    found = await session.exec(select(DataDirectoryRow.path).where(col(DataDirectoryRow.object_uuid) == key).order_by(col(DataDirectoryRow.path)))
    return list(found.all())
