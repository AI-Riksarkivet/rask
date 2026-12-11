"""The warehouse registry: one row of ``rask.warehouses`` a warehouse, in the catalog's database (ADR 0230), and the
reads every service makes of it.

A warehouse is one bucket owned by one project, and its id is the first segment of every name beneath it ([[LH-593]]).
The catalog owns the writes (``catalog.services.warehouses``); the row and these reads live here because maintenance
reads the warehouses too, as a role that may read them and change none: which buckets a pass maintains, whose project's
policy may govern a table, which roots the purge and the trash release read.

A bucket is one warehouse's by the table's unique constraint (:data:`WAREHOUSE_BUCKET`), and a warehouse names its
project by a foreign key (:data:`WAREHOUSE_PROJECT`). A warehouse deleted with its bytes kept keeps its row, marked
``deleted_at``, as the claim that keeps its bucket its project's until a delete with purge removes the bytes and the row.
A create holds the row it acts on for its attempt and a request's lease before it touches the store: a claim it files
where no row holds the id (``claim_attempt``, ``claim_since``), or the warehouse's own row, standing or kept deleted
(``held_by``, ``held_since``). Every read here answers only the warehouses that stand; a reader of rows that do not
stand tells a claim (:attr:`WarehouseRecord.is_claim`) from a warehouse deleted with its bytes kept.
"""

from datetime import datetime
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, Double, Text, false, func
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

#: The constraint holding a bucket to one warehouse.
WAREHOUSE_BUCKET: Final = "warehouses_bucket"
#: The foreign key naming a warehouse's project.
WAREHOUSE_PROJECT: Final = "warehouses_project_fkey"


class DeleteMode(StrEnum):
    """What a drop under a warehouse does (ADR 0146), as its row's ``delete_mode`` keeps it."""

    #: The table and its data are deleted at once.
    HARD = "hard"
    #: The table is deregistered and kept recoverable for the row's ``trash_grace_days``.
    SOFT = "soft"
    #: A request's word for "the estate's grace period": it clears the warehouse's own profile, and no row keeps it.
    ESTATE = "estate"


class WarehouseStatus(StrEnum):
    """Whether a warehouse serves: ``deactivated`` is offboarding's first step, after which every operation beneath it is
    refused and nothing rewrites its data."""

    ACTIVE = "active"
    DEACTIVATED = "deactivated"


class WarehouseRow(SQLModel, table=True):
    """A warehouse as the catalog's database keeps it, shaped as revisions 0005, 0014, 0030 and 0031 create it."""

    __tablename__ = "warehouses"
    __table_args__ = ({"schema": SCHEMA},)

    id: str = RowField(sa_column=Column(Text, primary_key=True))
    project: str = RowField(sa_column=Column(Text, nullable=False))
    bucket: str = RowField(sa_column=Column(Text, nullable=False))
    #: The object store the bucket is in, where a request named it; ``None`` is the estate's.
    endpoint: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The warehouse's own delete profile; ``None`` takes the estate's grace period. Held to ``hard`` and ``soft`` by the
    #: table's CHECK, and to a grace period exactly while soft.
    delete_mode: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    trash_grace_days: float | None = RowField(default=None, sa_column=Column(Double, nullable=True))
    status: str = RowField(default=WarehouseStatus.ACTIVE.value, sa_column=Column(Text, nullable=False, server_default="active"))
    protected: bool = RowField(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    protected_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: Who owns the warehouse's declaration (``git``); ``None``, its own doors do.
    managed_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    is_primary: bool = RowField(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    created_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    #: When a delete that kept the bucket's bytes ended the warehouse; ``None`` while it stands.
    deleted_at: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Who started the warehouse's delete, while it runs; ``None`` when none is running.
    deleting_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    #: The one attempt running the delete, and since when: another delete takes it over only past the lease.
    deleting_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    deleting_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Set only on a create's claim, which does not stand: the attempt holding it and since when, on the database's clock
    #: (a create takes it over, and the catalog's timer withdraws it, past a request's lease).
    claim_attempt: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    claim_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: Set only on a warehouse's own row, standing or kept deleted, while a create of it touches the store: the attempt
    #: holding it and since when, on the database's clock (taken over, and withdrawn by the timer, past a request's lease).
    held_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    held_since: datetime | None = RowField(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class WarehouseRecord(BaseModel):
    """A warehouse as its row holds it."""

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
    primary: bool = False
    created_at: datetime
    deleted_at: datetime | None = None
    deleting_by: str | None = None
    #: The attempt holding a create's claim; ``None`` on a warehouse, standing or deleted.
    claim_attempt: str | None = None
    #: The attempt of a create holding the warehouse's own row; ``None`` on a claim, and while no create holds it.
    held_by: str | None = None

    @property
    def is_claim(self) -> bool:
        """Whether the row is a create's claim on its id and bucket, which no door serves as a warehouse."""
        return self.claim_attempt is not None

    @property
    def holding_attempt(self) -> str | None:
        """The attempt of the create holding the row, its claim or the warehouse's own row; ``None`` while none does."""
        return self.claim_attempt or self.held_by

    @property
    def root_uri(self) -> str:
        """The root every table of the warehouse lives under: its bucket's."""
        return f"s3://{self.bucket}"

    @property
    def is_being_deleted(self) -> bool:
        """Whether a delete has started ending the warehouse, which no create acts on until it has ended."""
        return self.deleting_by is not None

    @property
    def is_deactivated(self) -> bool:
        """Whether the warehouse is quarantined: offboarding's first step, after which nothing rewrites its data."""
        return self.status is WarehouseStatus.DEACTIVATED

    def grace_days(self, *, estate: float) -> float:
        """The days a drop under the warehouse stays recoverable, 0 for a destroying drop; ``estate`` where the row names
        no profile of its own."""
        if self.delete_mode is None or self.delete_mode is DeleteMode.ESTATE:
            return estate
        return 0.0 if self.delete_mode is DeleteMode.HARD else float(self.trash_grace_days or 0)


def warehouse_record(row: WarehouseRow) -> WarehouseRecord:
    """The warehouse ``row`` keeps, as every reader reads it."""
    return WarehouseRecord.model_validate({**row.model_dump(exclude={"is_primary"}), "primary": row.is_primary})


async def get_warehouse(session: AsyncSession, warehouse_id: str) -> WarehouseRecord | None:
    """The warehouse ``warehouse_id`` while it stands, or ``None``: no row holds the id, the row is a deleted warehouse's,
    or the id is no control id, which no row can hold.

    A warehouse is the first segment of every name beneath it ([[LH-593]]), so a table's warehouse is read by the table's
    own first segment, one read whatever the registry holds. The estate's own warehouse has no row, so the caller tells
    it apart before asking.
    """
    if not CONTROL_ID_RE.fullmatch(warehouse_id):
        return None
    row = (await session.exec(select(WarehouseRow).where(col(WarehouseRow.id) == warehouse_id, col(WarehouseRow.deleted_at).is_(None)))).first()
    return None if row is None else warehouse_record(row)


async def standing_warehouses(session: AsyncSession) -> list[WarehouseRecord]:
    """Every warehouse that stands, by id."""
    rows = await session.exec(select(WarehouseRow).where(col(WarehouseRow.deleted_at).is_(None)).order_by(col(WarehouseRow.id)))
    return [warehouse_record(row) for row in rows]


def maintainable_buckets(records: list[WarehouseRecord]) -> list[str]:
    """The buckets whose datasets are maintained, sorted and de-duplicated.

    DEACTIVATED warehouses are excluded, and that is a decision rather than an oversight. Deactivate
    is offboarding step one — the resolver already 403s every operation on a quarantined tenant's
    namespaces — so compacting and reclaiming its version history would be the one process still
    rewriting data the estate has said nobody may touch. A reactivated warehouse is swept again on
    the next tick, having lost nothing but a cycle of maintenance.
    """
    return sorted({record.bucket for record in records if not record.is_deactivated})
