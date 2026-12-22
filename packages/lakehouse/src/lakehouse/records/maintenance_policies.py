"""Maintenance policies and cadence stamps: the catalog writes a policy, and maintenance reads the one governing a table.

A table's or namespace's policy is keyed by its uuid, so a rename keeps it and a later object of the same name does not
inherit it; a project's is keyed by the project id. One policy governs a table, and supplies every setting: the table's
own, else the nearest namespace's, else its project's, else maintenance's defaults.
"""

import uuid as uuids
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, DateTime, ForeignKey, Text, Uuid, and_, func, literal, or_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records.governed_objects import standing, written_while_it_stands
from lakehouse.records.warehouse_records import WarehouseRow
from lakehouse.storage.options import on_s3
from lakehouse.storage.uri import split_s3_uri


__all__ = [
    "CadenceStampRow",
    "PolicyKind",
    "PolicyRecord",
    "PolicyRow",
    "PolicySettings",
    "governing_policy",
    "last_stamp",
    "policy_record",
    "stamp",
]


#: What a policy governs: one table, a namespace and every table under it, or every table in a project's warehouses.
type PolicyKind = Literal["table", "namespace", "project"]

#: The kinds whose rows are keyed by the object's uuid; a project's is keyed by its id.
_UUID_KEYED_KINDS: Final = frozenset({"table", "namespace"})


class PolicyRow(SQLModel, table=True):
    """A maintenance policy as the database keeps it; `name` is the object's name when the policy was set, or the project's id."""

    __tablename__ = "maintenance_policies"
    __table_args__ = ({"schema": SCHEMA},)

    #: The table's CHECK holds the same three kinds.
    kind: PolicyKind = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    key: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    name: str = RowField(sa_column=Column(Text, nullable=False))
    location: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    buckets: list[str] = RowField(default_factory=list, sa_column=Column(ARRAY(Text), nullable=False, server_default="{}"))
    settings: dict[str, Any] = RowField(sa_column=Column(JSONB, nullable=False))
    set_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class PolicySettings(BaseModel):
    """The settings of a stored policy that maintenance acts on.

    It must accept every setting the catalog's `PolicyRequest` admits, whose upper limits it leaves out.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    retention_days: int | None = Field(default=None, ge=1)
    retain_versions: int | None = Field(default=None, ge=1)
    cleanup_enabled: bool = True
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    compact_interval_hours: int | None = Field(default=None, ge=1)
    target_rows_per_fragment: int | None = Field(default=None, ge=1)

    def age_bound(self, *, default: timedelta) -> timedelta | None:
        """The age a version must reach before it may be removed, or `None` for no age bound; `default` is the estate's.

        `retain_versions` alone sets no age bound: the default on top of it would keep every younger version, whatever
        the count.
        """
        if self.retention_days is not None:
            return timedelta(days=self.retention_days)
        return default if self.retain_versions is None else None


class PolicyRecord(BaseModel):
    """One maintenance policy: what it governs, and its settings as they were stored, kept as extra fields."""

    model_config = ConfigDict(extra="allow", frozen=True)

    kind: PolicyKind
    #: The object's name when the policy was set, for display, or the project's id.
    id: str = ""
    #: The table's or the namespace's uuid; `None` for a project.
    uuid: str | None = None
    #: The buckets of a project's active warehouses when the policy was set; no dataset is matched by them.
    buckets: list[str] = Field(default_factory=list)
    #: A table's location when the policy was set, by which a listing finds the name the table has now.
    location: str | None = None

    @model_validator(mode="after")
    def _names_what_its_kind_is_matched_by(self) -> Self:
        if self.kind in _UUID_KEYED_KINDS:
            if not self.uuid:
                raise ValueError(f"a {self.kind} policy record names no uuid")
        elif not self.id or not self.buckets:
            raise ValueError("a project policy record names no id, or no bucket")
        return self

    @property
    def key(self) -> str:
        """What the record is stored under: the uuid of a table or namespace, the id of a project."""
        return str(self.uuid) if self.kind in _UUID_KEYED_KINDS else self.id

    @property
    def settings(self) -> PolicySettings:
        """The settings the record holds, parsed."""
        return PolicySettings.model_validate(self.stored())

    @property
    def keeps_whole_history(self) -> bool:
        """Whether the policy keeps every version of what it governs, as a legal hold does, so none may be removed."""
        return not self.settings.cleanup_enabled

    def stored(self) -> dict[str, Any]:
        """The record as a dict, without a `uuid`, `buckets` or `location` it does not name."""
        raw = self.model_dump()
        for field, named in (("uuid", self.uuid), ("buckets", self.buckets), ("location", self.location)):
            if not named:
                del raw[field]
        return raw


def policy_record(row: PolicyRow) -> PolicyRecord:
    """The policy `row` keeps."""
    uuid = row.key if row.kind in _UUID_KEYED_KINDS else None
    return PolicyRecord.model_validate({**row.settings, "kind": row.kind, "id": row.name, "uuid": uuid, "buckets": row.buckets, "location": row.location})


async def governing_policy(session: AsyncSession, *, table_uuid: str, namespace_uuids: Sequence[str], location: str) -> PolicyRecord | None:
    """The policy governing the table `table_uuid` at `location` and every branch of it, or `None` for the defaults.

    A project is found by the warehouse that holds the location's bucket, active or not.

    Args:
        session: A session on the catalog's database.
        table_uuid: The table's uuid.
        namespace_uuids: The uuids of the namespaces above the table, outermost first.
        location: The table's location.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        InternalError: The database refused the read.
    """
    bucket = split_s3_uri(location)[0] if on_s3(location) else ""
    wanted = [and_(col(PolicyRow.kind) == "table", col(PolicyRow.key) == table_uuid)]
    if namespace_uuids:
        wanted.append(and_(col(PolicyRow.kind) == "namespace", col(PolicyRow.key).in_(list(namespace_uuids))))
    if bucket:
        holder = select(WarehouseRow.project).where(col(WarehouseRow.bucket) == bucket).scalar_subquery()
        wanted.append(and_(col(PolicyRow.kind) == "project", col(PolicyRow.key) == holder))
    rows = {(row.kind, row.key): row for row in await session.exec(select(PolicyRow).where(or_(*wanted)))}
    if (own := rows.get(("table", table_uuid))) is not None:
        return policy_record(own)
    for namespace_uuid in reversed(namespace_uuids):
        if (nearest := rows.get(("namespace", namespace_uuid))) is not None:
            return policy_record(nearest)
    tenant = next((row for (kind, _), row in rows.items() if kind == "project"), None)
    return policy_record(tenant) if tenant is not None else None


class CadenceStampRow(SQLModel, table=True):
    """When a pass last maintained one dataset of a table, and the policy it ran under.

    Each branch is a dataset with its own stamp: with a shared one, a pass of one branch would hold back the others until
    the interval elapsed. The stamps go with the table's row in `rask.governed_objects`.
    """

    __tablename__ = "cadence_stamps"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuids.UUID = RowField(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    dataset: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The policy the pass ran under, as `<kind>:<key>`.
    policy: str = RowField(sa_column=Column(Text, nullable=False))
    maintained_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False))


def _stamped_under(record: PolicyRecord) -> str:
    return f"{record.kind}:{record.key}"


async def last_stamp(session: AsyncSession, record: PolicyRecord, *, table_uuid: str, uri: str) -> datetime | None:
    """When a pass last maintained the dataset `uri` of the table `table_uuid` under the policy `record`, or `None`.

    A stamp taken under another policy does not count.
    """
    stamped = await session.exec(
        select(col(CadenceStampRow.maintained_at)).where(
            col(CadenceStampRow.object_uuid) == uuids.UUID(table_uuid),
            col(CadenceStampRow.dataset) == uri,
            col(CadenceStampRow.policy) == _stamped_under(record),
        )
    )
    return stamped.first()


async def stamp(session: AsyncSession, record: PolicyRecord, *, table_uuid: str, uri: str, at: AwareDatetime) -> bool:
    """Record a pass at `at` on the dataset `uri` of the table `table_uuid`, over the dataset's last stamp.

    Returns:
        `False`, with nothing written, when the table's row is gone.
    """
    owner = uuids.UUID(table_uuid)
    rows = select(literal(owner, Uuid), literal(uri, Text), literal(_stamped_under(record), Text), literal(at, DateTime(timezone=True))).where(standing(owner))
    statement = insert(CadenceStampRow).from_select(["object_uuid", "dataset", "policy", "maintained_at"], rows)
    excluded = statement.excluded
    upsert = statement.on_conflict_do_update(
        index_elements=["object_uuid", "dataset"], set_={"policy": excluded.policy, "maintained_at": excluded.maintained_at}
    ).returning(col(CadenceStampRow.object_uuid))
    return await written_while_it_stands(session, upsert)
