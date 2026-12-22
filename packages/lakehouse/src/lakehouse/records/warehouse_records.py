"""The warehouses, as rows of `rask.warehouses` in the catalog's database. Only the catalog writes them.

A warehouse is one bucket of one project, and its id is the first segment of every name in it.

A row with `deleted_at` set is not a warehouse any more, and every read here leaves it out. It is either a deleted
warehouse whose bytes were kept, which keeps its bucket for its project, or the claim of a create that is under way
(`WarehouseRecord.is_claim`).
"""

from datetime import datetime
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, Double, ForeignKey, Index, Text, UniqueConstraint, false, func
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.naming import CONTROL_ID_RE


__all__ = [
    "WAREHOUSE_BUCKET",
    "WAREHOUSE_PROJECT",
    "DeleteMode",
    "WarehouseRecord",
    "WarehouseRow",
    "WarehouseStatus",
    "get_warehouse",
    "maintainable_buckets",
    "standing_warehouses",
    "warehouse_record",
]

#: The constraint that gives a bucket to one warehouse only.
WAREHOUSE_BUCKET: Final = "warehouses_bucket"
#: The foreign key to a warehouse's project.
WAREHOUSE_PROJECT: Final = "warehouses_project_fkey"


class DeleteMode(StrEnum):
    """What dropping a table in a warehouse does."""

    #: The table and its data are deleted at once.
    HARD = "hard"
    #: The table can be restored for `trash_grace_days`.
    SOFT = "soft"
    #: The estate's grace period applies. Requests use it to clear a warehouse's own setting, so no row holds it.
    ESTATE = "estate"


class WarehouseStatus(StrEnum):
    """Whether a warehouse is in use.

    While it is deactivated, every operation on its tables and namespaces is refused, except a revoke.
    """

    ACTIVE = "active"
    DEACTIVATED = "deactivated"


class WarehouseRow(SQLModel, table=True):
    """A warehouse's row."""

    __tablename__ = "warehouses"
    __table_args__ = (
        UniqueConstraint("bucket", name=WAREHOUSE_BUCKET),
        Index("warehouses_by_project", "project"),
        Index("warehouses_listing", "created_at", "id"),
        {"schema": SCHEMA},
    )

    id: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    project: str = RowField(sa_column=Column(Text(collation="C"), ForeignKey(f"{SCHEMA}.projects.id", name=WAREHOUSE_PROJECT), nullable=False))
    bucket: str = RowField(sa_column=Column(Text(collation="C"), nullable=False))
    #: The object store the bucket is in, or `None` for the estate's.
    endpoint: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: `hard` or `soft`, or `None` for the estate's grace period. Only `soft` has `trash_grace_days`.
    delete_mode: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    trash_grace_days: float | None = RowField(default=None, sa_column=Column(Double, nullable=True))
    status: str = RowField(default=WarehouseStatus.ACTIVE.value, sa_column=Column(Text, nullable=False, server_default="active"))
    protected: bool = RowField(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    protected_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: `git` where the warehouse is declared in git, or `None` where it is managed through the API.
    managed_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    # The table also has `is_primary`, which the previous release's pods still write. The next release drops it, and until
    # then its server default fills it (ADR 0230).
    created_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    #: Set on a warehouse that was deleted with its bytes kept, and on a create's claim.
    deleted_at: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: The principal who started the warehouse's delete, until the delete is finished.
    deleting_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The attempt that runs the delete, and since when. Another one can take over after the lease.
    deleting_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    deleting_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Set only on a create's claim: the attempt that holds it, and since when on the database's clock. After a request's
    #: lease another create can take the claim over, and the catalog's timer removes it.
    claim_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    claim_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: The same for a create that acts on a warehouse's existing row, deleted or not.
    held_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    held_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class WarehouseRecord(BaseModel):
    """A warehouse, or a create's claim on one."""

    model_config = ConfigDict(frozen=True)

    id: str
    project: str
    bucket: str
    endpoint: str | None = None
    delete_mode: DeleteMode | None = None
    trash_grace_days: float | None = None
    status: WarehouseStatus = WarehouseStatus.ACTIVE
    protected: bool = False
    protected_by: str | None = None
    managed_by: str | None = None
    created_at: datetime
    deleted_at: datetime | None = None
    deleting_by: str | None = None
    #: The create attempt that holds the claim, where this is one.
    claim_attempt: str | None = None
    #: The create attempt that holds the warehouse's existing row, if any.
    held_by: str | None = None

    @property
    def is_claim(self) -> bool:
        """Whether this is only a create's claim on the id and the bucket."""
        return self.claim_attempt is not None

    @property
    def holding_attempt(self) -> str | None:
        """The create attempt that holds the row, whether as a claim or as an existing warehouse."""
        return self.claim_attempt or self.held_by

    @property
    def root_uri(self) -> str:
        """The root of the warehouse's bucket, where its tables are."""
        return f"s3://{self.bucket}"

    @property
    def is_being_deleted(self) -> bool:
        """Whether a delete of the warehouse has started and not finished."""
        return self.deleting_by is not None

    @property
    def is_deactivated(self) -> bool:
        """Whether the warehouse is deactivated."""
        return self.status is WarehouseStatus.DEACTIVATED

    def grace_days(self, *, estate: float) -> float:
        """The days a dropped table can be restored, 0 for never. `estate` applies where the warehouse sets nothing."""
        if self.delete_mode is None or self.delete_mode is DeleteMode.ESTATE:
            return estate
        return 0.0 if self.delete_mode is DeleteMode.HARD else float(self.trash_grace_days or 0)


def warehouse_record(row: WarehouseRow) -> WarehouseRecord:
    """The warehouse a row holds."""
    return WarehouseRecord.model_validate(row.model_dump())


async def get_warehouse(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """The warehouse with this id, or `None` where there is none or it is deleted.

    The estate's own warehouse has no row, so check for it before calling this.
    """
    if not CONTROL_ID_RE.fullmatch(warehouse_id):
        return None
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None)))).first()
    return None if row is None else warehouse_record(row)


async def standing_warehouses(session: AsyncSession) -> list[WarehouseRecord]:
    """Every warehouse by id, without the deleted ones and the claims."""
    rows = await session.exec(select(WarehouseRow).where(col(WarehouseRow.deleted_at).is_(None)).order_by(col(WarehouseRow.id)))
    return [warehouse_record(row) for row in rows]


def maintainable_buckets(records: list[WarehouseRecord]) -> list[str]:
    """The buckets that maintenance works in, sorted.

    Those of deactivated warehouses are left out, since nothing may change the data there.
    """
    return sorted({record.bucket for record in records if not record.is_deactivated})
