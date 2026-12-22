"""Finds the tables in `rask.governed_objects` by name, uuid, place and label, and counts them beneath a warehouse.

A search finds every row that is not dropped. A row owing a create, a register or a deregister may be of a table that opens,
or of one that never comes to be, which only its name's lookup in the store tells: such a row is found as not `settled`, for
the caller to look up. A count looks nothing up and leaves those rows out. Both queries read a partial index over the rows
not dropped (revision 0034).

Names compare by code point (`COLLATE "C"`), so the tables beneath a name are one range of the index, from `<name>$` up to
the name followed by the character after `$`. Postgres uses the index for a range under a generic plan too, which it does
not for a `LIKE` with a bound pattern.
"""

from collections.abc import Collection
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Text, Uuid, and_, any_, bindparam, exists, func, literal, literal_column, or_, text, tuple_
from sqlalchemy import select as core_select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core.rows import LabelDefinitionRow, LabelRow
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records.governed_objects import GovernedObjectRow


__all__ = ["MAX_QUERY_LENGTH", "Among", "Beneath", "FoundTable", "SearchKey", "TableSearch", "count_beneath", "search_page", "settled_by_name"]

#: The longest text a search takes, in characters: the longest one segment of a name can be.
MAX_QUERY_LENGTH: Final = 255

#: The character after the delimiter by code point: `<name>$` up to `<name>%` is every name beneath `<name>`.
_PAST_THE_DELIMITER: Final = chr(ord(CATALOG_DELIMITER) + 1)


class TableSearch(BaseModel):
    """What a search matches: each filter given narrows it, and with none every table not dropped matches.

    Attributes:
        text: Matches a name holding it, in any case, or the uuid it spells.
        warehouse: A name the table lies beneath.
        namespace: A name the table lies beneath.
        label: The name of a label the table carries, as its project defines it.
    """

    model_config = ConfigDict(frozen=True)

    text: str | None = None
    warehouse: str | None = None
    namespace: str | None = None
    label: str | None = None


class Among(BaseModel):
    """What a search is narrowed to before each table is judged; `None` does not narrow."""

    model_config = ConfigDict(frozen=True)

    uuids: frozenset[UUID] | None = None
    warehouses: frozenset[str] | None = None


class SearchKey(BaseModel):
    """The table a page of a search resumes after."""

    model_config = ConfigDict(frozen=True)

    name: str
    uuid: UUID


class FoundTable(BaseModel):
    """A table a search found. Its grants are held by the uuid.

    Attributes:
        settled: Whether the row alone says the table opens: it owes no step but a rename.
        location: Where the row places the table, as `<bucket>/<key>`.
        protected: Whether a drop is refused until the protection is lifted or the drop is forced.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    uuid: UUID
    settled: bool
    location: str | None
    protected: bool

    @property
    def key(self) -> SearchKey:
        """The key of the page after this table."""
        return SearchKey(name=self.name, uuid=self.uuid)


def _not_dropped() -> ColumnElement[bool]:
    """The row of a table that is not dropped.

    The constant is written into the statement. psycopg prepares a statement after five executions, and under the generic
    plan Postgres cannot match a bound `kind` to the partial index's predicate.
    """
    return and_(col(GovernedObjectRow.kind) == literal_column("'table'"), col(GovernedObjectRow.dropped_at).is_(None))


def _beneath(name: str) -> ColumnElement[bool]:
    """Every name beneath `name`."""
    named = col(GovernedObjectRow.name)
    return and_(named >= f"{name}{CATALOG_DELIMITER}", named < f"{name}{_PAST_THE_DELIMITER}")


def _uuid_spelled(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _matching(wanted: TableSearch) -> list[ColumnElement[bool]]:
    """The conditions a row meets to be found by `wanted`."""
    conditions = [_not_dropped()]
    conditions.extend(_beneath(place) for place in (wanted.warehouse, wanted.namespace) if place is not None)
    if wanted.text is not None:
        # Folded in the database's collation: under the column's `COLLATE "C"`, `lower` folds ASCII only.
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


def _narrowed(among: Among) -> list[ColumnElement[bool]]:
    """The conditions a row meets to lie in `among`. Each list is one array, which binds one parameter whatever its length."""
    conditions: list[ColumnElement[bool]] = []
    if among.uuids is not None:
        conditions.append(col(GovernedObjectRow.object_uuid) == any_(literal(sorted(among.uuids), ARRAY(Uuid))))
    if among.warehouses is not None:
        conditions.append(func.split_part(col(GovernedObjectRow.name), CATALOG_DELIMITER, 1) == any_(literal(sorted(among.warehouses), ARRAY(Text))))
    return conditions


async def search_page(session: AsyncSession, wanted: TableSearch, *, after: SearchKey | None, limit: int, among: Among) -> list[FoundTable]:
    """Up to `limit` tables not dropped, matching `wanted` in `among`, after `after`, by name and then uuid.

    A text few names hold is slow: the index is read past `after` until the page fills.
    """
    statement = core_select(
        col(GovernedObjectRow.name),
        col(GovernedObjectRow.object_uuid),
        col(GovernedObjectRow.owed_step),
        col(GovernedObjectRow.claimed_path),
        col(GovernedObjectRow.protected),
    ).where(*_matching(wanted), *_narrowed(among))
    if after is not None:
        statement = statement.where(tuple_(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid)) > tuple_(after.name, after.uuid))
    in_order = statement.order_by(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid)).limit(limit)
    rows = await (await session.connection()).execute(in_order)
    return [
        FoundTable(name=str(name), uuid=object_uuid, settled=owed in (None, "rename"), location=location, protected=protected)
        for name, object_uuid, owed, location, protected in rows
    ]


async def settled_by_name(session: AsyncSession, names: Collection[str]) -> dict[str, str]:
    """The uuid of the table each of `names` names, by name, where exactly one standing row holds it and owes no step."""
    rows = await session.exec(
        select(col(GovernedObjectRow.name), col(GovernedObjectRow.object_uuid), col(GovernedObjectRow.owed_step)).where(
            col(GovernedObjectRow.kind) == literal_column("'table'"),
            col(GovernedObjectRow.dropped_at).is_(None),
            col(GovernedObjectRow.name) == any_(literal(sorted(names), ARRAY(Text(collation="C")))),
        )
    )
    held: dict[str, list[UUID | None]] = {}
    for name, object_uuid, owed in rows:
        held.setdefault(str(name), []).append(object_uuid if owed is None else None)
    return {name: str(found[0]) for name, found in held.items() if len(found) == 1 and found[0] is not None}


class Beneath(BaseModel):
    """How many tables lie directly in a name, and beneath each namespace directly in it."""

    model_config = ConfigDict(frozen=True)

    direct: int
    by_child: dict[str, int]

    @property
    def total(self) -> int:
        """The tables beneath the name at any depth."""
        return self.direct + sum(self.by_child.values())


#: The tables beneath a name whose row owes no step but a rename, by the namespace directly in it; `child` is NULL for the tables directly in it.
_COUNT_BENEATH: Final = text(
    "SELECT CASE WHEN strpos(rest, :delimiter) > 0 THEN split_part(rest, :delimiter, 1) END AS child, count(*) AS tables "
    "FROM (SELECT substr(name, :start) AS rest FROM rask.governed_objects "
    "WHERE kind = 'table' AND dropped_at IS NULL AND (owed_step IS NULL OR owed_step = 'rename') "
    "AND name >= :low AND name < :high) AS beneath GROUP BY 1"
)


async def count_beneath(session: AsyncSession, name: str) -> Beneath:
    """Count the tables beneath `name`, but those whose create, register or deregister is unfinished."""
    low = f"{name}{CATALOG_DELIMITER}"
    params = {"delimiter": CATALOG_DELIMITER, "start": len(low) + 1, "low": low, "high": f"{name}{_PAST_THE_DELIMITER}"}
    answered = await (await session.connection()).execute(_COUNT_BENEATH, params)
    counts = {row.child: int(row.tables) for row in answered}
    return Beneath(direct=counts.pop(None, 0), by_child=counts)
