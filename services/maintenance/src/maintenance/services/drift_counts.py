"""The last count of each category of maintenance's drift report, a row of `rask.drift_counts`."""

from collections.abc import Collection, Mapping

from sqlalchemy import Column, Integer, Text
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA


__all__ = ["DriftCountRow", "put_counts", "read_counts"]


class DriftCountRow(SQLModel, table=True):
    """One category's last count."""

    __tablename__ = "drift_counts"
    __table_args__ = ({"schema": SCHEMA},)

    category: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    items: int = RowField(sa_column=Column(Integer, nullable=False))


async def put_counts(session: AsyncSession, counts: Mapping[str, int]) -> None:
    """Write each category's count. A category that is not in `counts` keeps its last one."""
    if not counts:
        # An insert of no rows compiles to one row of defaults (SQLAlchemy 2.1.9), which the table refuses.
        return
    statement = insert(DriftCountRow).values([{"category": category, "items": items} for category, items in counts.items()])
    await session.exec(statement.on_conflict_do_update(index_elements=["category"], set_={"items": statement.excluded["items"]}))


async def read_counts(session: AsyncSession, categories: Collection[str]) -> dict[str, int]:
    """The last count of each of `categories` that has one."""
    held = await session.exec(select(DriftCountRow).where(col(DriftCountRow.category).in_(categories)))
    return {row.category: row.items for row in held.all()}
