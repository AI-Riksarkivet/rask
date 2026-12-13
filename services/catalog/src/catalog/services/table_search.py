"""The tables the catalog's own rows hold, found by name, uuid, place and label, and counted beneath a warehouse.

Every table has a row in ``rask.governed_objects`` from the door that makes it until its ending, holding the name
``__manifest`` holds it under (`lakehouse.records.table_rows`), so the catalog finds and counts tables in its database
and never walks a warehouse's directory catalog for it. A table STANDS here while its row is not dropped and owes no step
but a rename's: a create, register or deregister under way is a table that may not be, or may not stay, and a rename
moves only the name the row will hold. A standing row is one the partial index of revision 0034 holds, so a page of a
search and a warehouse's count read that index.

Names are compared by code point (``COLLATE "C"``, revision 0006), so the tables beneath a name are one range of the index:
from ``<name>$`` up to the same name followed by the character after ``$``. A range is a plan's index condition under
a generic plan as under a custom one, which a ``LIKE`` with a bound pattern is not.
"""

from collections.abc import Sequence
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Text, and_, bindparam, exists, func, literal, literal_column, or_, text, tuple_
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.pagination import refuse_nul
from catalog.core.rows import LabelDefinitionRow, LabelRow
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = ["MAX_QUERY_LENGTH", "Beneath", "FoundTable", "SearchKey", "TableSearch", "count_beneath", "search_page"]

#: The longest text a search matches: a name's segment is at most 255 characters (``identifiers.require_names``), so a
#: longer text spans segments, which a caller narrows with ``warehouse`` and ``namespace`` instead.
MAX_QUERY_LENGTH: Final = 255

#: The character after the delimiter in code point order: ``<name>$`` up to ``<name>%`` is every name beneath ``<name>``.
_PAST_THE_DELIMITER: Final = chr(ord(CATALOG_DELIMITER) + 1)


class TableSearch(BaseModel):
    """What a search matches: each given filter narrows it, and none given matches every standing table.

    ``text`` matches a name holding it, whatever the case, or the uuid it spells; ``warehouse`` and ``namespace`` are
    names a table lies beneath; ``label`` the name of a label the table carries, in its project's vocabulary.
    """

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    warehouse: str | None = None
    namespace: str | None = None
    label: str | None = None


class SearchKey(BaseModel):
    """Where a page of found tables resumes: after the table named ``name`` with uuid ``uuid``, its keyset order."""

    model_config = ConfigDict(frozen=True)

    name: str
    uuid: UUID

    @field_validator("name")
    @classmethod
    def _holds_no_nul(cls, value: str) -> str:
        return refuse_nul(value)


class FoundTable(BaseModel):
    """A standing table a search found: the name its row holds it under, and the uuid its grants are held by."""

    model_config = ConfigDict(frozen=True)

    name: str
    uuid: UUID

    @property
    def key(self) -> SearchKey:
        """The key a page after this table resumes from."""
        return SearchKey(name=self.name, uuid=self.uuid)


def _standing() -> ColumnElement[bool]:
    """A standing table's row, in the words of the index's own predicate plus the step a rename may owe.

    Every constant is written into the statement, never bound: under a generic plan, which psycopg prepares after five
    executions, a bound ``kind`` is a parameter Postgres cannot prove the partial index's predicate from.
    """
    return and_(
        col(GovernedObjectRow.kind) == literal_column("'table'"),
        col(GovernedObjectRow.dropped_at).is_(None),
        or_(col(GovernedObjectRow.owed_step).is_(None), col(GovernedObjectRow.owed_step) == literal_column("'rename'")),
    )


def _beneath(name: str) -> ColumnElement[bool]:
    """Every name beneath ``name``: one range of the index, by code point."""
    named = col(GovernedObjectRow.name)
    return and_(named >= f"{name}{CATALOG_DELIMITER}", named < f"{name}{_PAST_THE_DELIMITER}")


def _uuid_spelled(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _matching(wanted: TableSearch) -> list[ColumnElement[bool]]:
    """The conditions a standing table meets to be found by ``wanted``."""
    conditions = [_standing()]
    for place in (wanted.warehouse, wanted.namespace):
        if place is not None:
            conditions.append(_beneath(place))
    if wanted.text is not None:
        # Folded in the database's own collation, as the people who name tables read case: the name column compares by
        # code point, whose `lower` folds ASCII alone (measured on Postgres 19.0: `lower('RÄK' COLLATE "C")` is `rÄk`).
        folded = func.lower(col(GovernedObjectRow.name).collate("default"))
        held = func.strpos(folded, func.lower(bindparam("text", wanted.text, type_=Text))) > 0
        spelled = _uuid_spelled(wanted.text)
        conditions.append(held if spelled is None else or_(held, col(GovernedObjectRow.object_uuid) == spelled))
    if wanted.label is not None:
        carried = (
            select(literal(1))
            .select_from(LabelRow)
            .join(LabelDefinitionRow, and_(col(LabelDefinitionRow.id) == col(LabelRow.definition), col(LabelDefinitionRow.project) == col(LabelRow.project)))
            .where(col(LabelRow.object_uuid) == col(GovernedObjectRow.object_uuid), col(LabelDefinitionRow.name) == wanted.label)
        )
        conditions.append(exists(carried))
    return conditions


async def search_page(session: AsyncSession, wanted: TableSearch, *, after: SearchKey | None, limit: int) -> list[FoundTable]:
    """Up to ``limit`` standing tables ``wanted`` finds after ``after``, in the order of their names, then their uuids.

    One statement. The order is the index's, so a page of a text most names hold reads about the rows it answers, and
    one of a text few hold reads the index's entries past ``after`` until the page fills (measured on Postgres 19.0 at
    200,000 tables: 54 buffers and 0.1 ms for the first, 1,656 buffers and 24 ms for a text 20 names hold, index only).
    """
    statement = select(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid)).where(*_matching(wanted))
    if after is not None:
        statement = statement.where(tuple_(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid)) > tuple_(after.name, after.uuid))
    rows = await session.exec(statement.order_by(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid)).limit(limit))
    return [FoundTable(name=str(name), uuid=object_uuid) for name, object_uuid in rows]


class Beneath(BaseModel):
    """The standing tables beneath a name: those directly in it, and those beneath each namespace directly in it."""

    model_config = ConfigDict(frozen=True)

    direct: int
    by_child: dict[str, int]

    @property
    def total(self) -> int:
        """Every standing table beneath the name, at any depth."""
        return self.direct + sum(self.by_child.values())


#: The standing tables beneath a name, grouped by the segment after it: a table's own name where it lies directly in the
#: name (``child`` NULL), else the namespace directly in the name that it lies beneath. One range of the index.
_COUNT_BENEATH: Final = text(
    "SELECT CASE WHEN strpos(rest, :delimiter) > 0 THEN split_part(rest, :delimiter, 1) END AS child, count(*) AS tables "
    "FROM (SELECT substr(name, :start) AS rest FROM rask.governed_objects "
    "WHERE kind = 'table' AND dropped_at IS NULL AND (owed_step IS NULL OR owed_step = 'rename') "
    "AND name >= :low AND name < :high) AS beneath GROUP BY 1"
)


async def count_beneath(session: AsyncSession, name: str) -> Beneath:
    """The standing tables beneath ``name``, in one statement (measured on Postgres 19.0: 10,000 of 200,000 tables in 3 ms,
    439 buffers, a bitmap scan of the index)."""
    low = f"{name}{CATALOG_DELIMITER}"
    params = {"delimiter": CATALOG_DELIMITER, "start": len(low) + 1, "low": low, "high": f"{name}{_PAST_THE_DELIMITER}"}
    rows: Sequence[tuple[str | None, int]] = list(await (await session.connection()).execute(_COUNT_BENEATH, params))
    direct = sum(count for child, count in rows if child is None)
    return Beneath(direct=direct, by_child={child: count for child, count in rows if child is not None})
