"""Maintenance policies (#50, ADR 0230): the catalog↔maintenance contract, so it lives in lakehouse. The catalog writes a
policy (its owner-gated doors) and maintenance reads the one that governs a
table, each in the catalog's database under a role of its own.

Each policy is a row of ``rask.maintenance_policies`` (:class:`PolicyRow`), keyed by its kind and its key:

* table policy — keyed by the table's ``uuid`` (ADR 0173 §8, [[LH-523]]), so a rename keeps it and a table created later
  under the same name holds none of it;
* namespace policy — keyed by the namespace's ``uuid``, governing every table under the namespace;
* project policy (#84) — the tenant-wide default, keyed by the project id: it carries ``buckets`` (the project's active
  warehouse buckets, resolved from the warehouse registry at set time), matched at the bucket level.

A table or namespace row also keeps the object's name as it was when the policy was set, for display. Resolution
(:func:`governing_policy`, :func:`resolve_policy`): a table policy wins over the nearest namespace policy wins over a project
policy wins over maintenance's global defaults.

A row's settings are the policy as the catalog's door validated it when it was set (`catalog.schemas.PolicyRequest`): the
catalog's role alone writes the table, so a malformed policy is refused when it is set and never stored. Every reader still
reads a setting through :class:`PolicySettings`, the door's types, so ``"false"`` is never true.

Fields: ``retention_days`` / ``retain_versions`` (old-version cleanup overrides — Lance itself exempts tag-pinned versions
from cleanup, so every tagged version survives any policy), ``compact_enabled`` (opt a dataset out of maintenance
entirely), ``compact_interval_hours`` (cadence — maintenance skips the dataset until the interval has elapsed since its last
maintenance; maintenance records that stamp as a row of ``rask.cadence_stamps`` under its own role, which the table's
ending deletes).
"""

import logging
import uuid as uuids
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, DateTime, ForeignKey, Text, Uuid, and_, any_, func, literal, or_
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
    "resolve_policy",
    "stamp",
]


log = logging.getLogger(__name__)


#: What a policy governs: one table, a namespace and every table under it, or a project's buckets.
type PolicyKind = Literal["table", "namespace", "project"]

#: The kinds whose rows are keyed by the object's uuid; a project's is keyed by its id.
_UUID_KEYED_KINDS: Final = frozenset({"table", "namespace"})


class PolicyRow(SQLModel, table=True):
    """A maintenance policy as the catalog's database keeps it: written by the catalog, read by maintenance under a role
    that may read it and nothing else. ``settings`` is the policy as the catalog's door validated it; ``name`` the object's
    name when the policy was set, a project's id."""

    __tablename__ = "maintenance_policies"
    __table_args__ = ({"schema": SCHEMA},)

    #: Held to the three kinds by the table's CHECK as well.
    kind: PolicyKind = RowField(sa_column=Column(Text, primary_key=True))
    key: str = RowField(sa_column=Column(Text, primary_key=True))
    name: str = RowField(sa_column=Column(Text, nullable=False))
    location: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    buckets: list[str] = RowField(default_factory=list, sa_column=Column(ARRAY(Text), nullable=False, server_default="{}"))
    settings: dict[str, Any] = RowField(sa_column=Column(JSONB, nullable=False))
    set_by: str | None = RowField(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class PolicySettings(BaseModel):
    """What a stored policy record tells maintenance, parsed strictly: every reader of a setting reads it here, each time
    it reads one (:attr:`PolicyRecord.settings`), so no reader takes a setting the strict parse would refuse.

    A row holds the policy as the catalog's door validated it (``catalog.schemas.PolicyRequest``), so this parse never
    refuses one: every setting the door admits, this reads. It reads them with the door's types all the same, so a
    reader never takes ``bool("false")`` for true. Of the door's bounds only the floors are kept, each a value below which
    the setting has no meaning (a retention of no days, a cadence of no hours, a fragment of no rows); its ceilings are the
    door's to keep for what it is asked. The record's own identity (``kind``, ``id``, ``uuid``, ``buckets``) and the
    settings only the catalog reads are not maintenance's, and are left to their readers.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    retention_days: int | None = Field(default=None, ge=1)
    retain_versions: int | None = Field(default=None, ge=1)
    cleanup_enabled: bool = True
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    compact_interval_hours: int | None = Field(default=None, ge=1)
    target_rows_per_fragment: int | None = Field(default=None, ge=1)


class PolicyRecord(BaseModel):
    """One maintenance policy: what it governs, and the settings its door stored.

    The identity is typed and checked: a record of no known kind, or one that names nothing its kind is matched by (a
    table's or a namespace's ``uuid``, a project's ``id`` and ``buckets``), could never match a dataset and is no policy.
    The settings ride as the door stored them (``extra="allow"``) and are parsed where one is read (:attr:`settings`).
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    kind: PolicyKind
    #: The object's name as it was when the policy was set, for display; a project's is its id, which keys the record.
    id: str = ""
    #: The table's or the namespace's uuid, which keys the record ([[LH-523]]); a project's record carries none.
    uuid: str | None = None
    #: A project's active warehouse buckets, resolved at set time, which a dataset is matched by.
    buckets: list[str] = Field(default_factory=list)
    #: A table's location when the policy was set, by which a listing names the table as it is named now.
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
        """What the record is stored under: its object's ``uuid`` for a table or namespace, its ``id`` for a project."""
        return str(self.uuid) if self.kind in _UUID_KEYED_KINDS else self.id

    @property
    def settings(self) -> PolicySettings:
        """The settings the record holds, read with the door's types."""
        return PolicySettings.model_validate(self.stored())

    @property
    def keeps_whole_history(self) -> bool:
        """Whether the policy keeps the whole version history of what it governs (``cleanup_enabled`` false: a legal hold,
        or a time-travel window that is the product), so nothing of that history is reclaimed."""
        return not self.settings.cleanup_enabled

    def stored(self) -> dict[str, Any]:
        """The record as it is written: every field its door stored, and a ``uuid``, ``buckets`` and ``location`` only
        where it names them."""
        raw = self.model_dump()
        for field, named in (("uuid", self.uuid), ("buckets", self.buckets), ("location", self.location)):
            if not named:
                del raw[field]
        return raw


def policy_record(row: PolicyRow) -> PolicyRecord:
    """The policy ``row`` keeps, as every reader reads it."""
    uuid = row.key if row.kind in _UUID_KEYED_KINDS else None
    return PolicyRecord.model_validate({**row.settings, "kind": row.kind, "id": row.name, "uuid": uuid, "buckets": row.buckets, "location": row.location})


async def governing_policy(session: AsyncSession, *, table_uuid: str, namespace_uuids: Sequence[str], location: str) -> PolicyRecord | None:
    """The policy governing the table ``table_uuid`` names, whose dataset is at ``location``, in one query: the table's
    own row, else the nearest namespace's in ``namespace_uuids`` (outermost first), else the row of the project whose
    warehouse holds the table's bucket, where that row names the bucket; ``None`` for the global defaults. The precedence
    is :func:`resolve_policy`'s; the project level differs only where several project rows name one bucket, which
    :func:`resolve_policy` refuses to choose between and the bucket's warehouse settles, since a bucket is one warehouse's
    (ADR 0230 §1).

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        InternalError: The database refused the read.
    """
    bucket = split_s3_uri(location)[0] if on_s3(location) else ""
    wanted = [and_(col(PolicyRow.kind) == "table", col(PolicyRow.key) == table_uuid)]
    if namespace_uuids:
        wanted.append(and_(col(PolicyRow.kind) == "namespace", col(PolicyRow.key).in_(list(namespace_uuids))))
    if bucket:
        # A create's claim holds the bucket for no warehouse yet, so it names no project whose policy governs it.
        holder = select(WarehouseRow.project).where(col(WarehouseRow.bucket) == bucket, col(WarehouseRow.claim_attempt).is_(None)).scalar_subquery()
        wanted.append(and_(col(PolicyRow.kind) == "project", col(PolicyRow.key) == holder, literal(bucket) == any_(col(PolicyRow.buckets))))
    rows = {(row.kind, row.key): row for row in await session.exec(select(PolicyRow).where(or_(*wanted)))}
    if (own := rows.get(("table", table_uuid))) is not None:
        return policy_record(own)
    for namespace_uuid in reversed(namespace_uuids):
        if (nearest := rows.get(("namespace", namespace_uuid))) is not None:
            return policy_record(nearest)
    tenant = next((row for (kind, _), row in rows.items() if kind == "project"), None)
    return policy_record(tenant) if tenant is not None else None


def resolve_policy(policies: list[PolicyRecord], uri: str, *, table_uuid: str, namespace_uuids: Sequence[str]) -> PolicyRecord | None:
    """The policy governing the table ``table_uuid`` names, whose dataset is ``uri`` (``s3://<bucket>/<path>``).

    The table's own record wins, else the record of the nearest namespace in ``namespace_uuids`` (the table's
    ancestors, outermost first), else a project record (#84) whose ``buckets`` contain the dataset's bucket,
    else ``None`` (maintenance's global defaults apply). A branch is its table's dataset too, so its table's
    record governs it.

    The project record is strictly the LAST fallback. A bucket belongs to one project, so DISTINCT project
    records both claiming the dataset's bucket are a registry misconfiguration (a possible cross-tenant
    claim): the tier then resolves to NO match with a warning — never first-encountered-wins, which would let
    record ordering decide whose retention policy destroys whose version history (audit 2026-07-23).
    """
    tables = _by_uuid(policies, "table")
    if table_uuid in tables:
        return tables[table_uuid]
    namespaces = _by_uuid(policies, "namespace")
    for namespace_uuid in reversed(namespace_uuids):
        if namespace_uuid in namespaces:
            return namespaces[namespace_uuid]
    return _project_policy(policies, uri)


def _by_uuid(policies: list[PolicyRecord], kind: PolicyKind) -> dict[str, PolicyRecord]:
    return {str(record.uuid): record for record in policies if record.kind == kind and record.uuid}


def _project_policy(policies: list[PolicyRecord], uri: str) -> PolicyRecord | None:
    """The one project record whose ``buckets`` contain the dataset's bucket, ``None`` when none or several do."""
    bucket = split_s3_uri(uri)[0]
    hits = [record for record in policies if record.kind == "project" and bucket in record.buckets]
    if len(hits) > 1:
        log.warning("maintenance_policy_project_overlap", extra={"bucket": bucket, "projects": sorted(record.id for record in hits)})
        return None
    return hits[0] if hits else None


class CadenceStampRow(SQLModel, table=True):
    """When a pass last maintained one dataset of a table, and the policy it ran under; shaped as revision 0022 creates it.

    A child of the table's row in ``rask.governed_objects``, so the table's ending deletes its stamps and a table registered
    later at the same location, which holds another uuid, starts unstamped. Per DATASET: a branch is a dataset of its own
    under its table's uuid, and a shared stamp would let one ref's pass starve the others until the interval elapsed.
    """

    __tablename__ = "cadence_stamps"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuids.UUID = RowField(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.governed_objects.object_uuid", ondelete="CASCADE"), primary_key=True))
    dataset: str = RowField(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The policy the pass ran under, as ``<kind>:<key>``.
    policy: str = RowField(sa_column=Column(Text, nullable=False))
    maintained_at: datetime = RowField(sa_column=Column(DateTime(timezone=True), nullable=False))


def _stamped_under(record: PolicyRecord) -> str:
    return f"{record.kind}:{record.key}"


async def last_stamp(session: AsyncSession, record: PolicyRecord, *, table_uuid: str, uri: str) -> datetime | None:
    """When a pass last maintained the dataset ``uri`` of the table ``table_uuid`` under the policy ``record``, or
    ``None``. A stamp taken under another policy paces nothing: the policy that governs now has not maintained the dataset
    yet."""
    stamped = await session.exec(
        select(col(CadenceStampRow.maintained_at)).where(
            col(CadenceStampRow.object_uuid) == uuids.UUID(table_uuid),
            col(CadenceStampRow.dataset) == uri,
            col(CadenceStampRow.policy) == _stamped_under(record),
        )
    )
    return stamped.first()


async def stamp(session: AsyncSession, record: PolicyRecord, *, table_uuid: str, uri: str, at: AwareDatetime) -> bool:
    """Record a pass at ``at`` on the dataset ``uri`` of the table ``table_uuid`` under the policy ``record``, over the
    dataset's last stamp; ``False`` when the table has no row any more, and nothing is written."""
    owner = uuids.UUID(table_uuid)
    rows = select(literal(owner, Uuid), literal(uri, Text), literal(_stamped_under(record), Text), literal(at, DateTime(timezone=True))).where(standing(owner))
    statement = insert(CadenceStampRow).from_select(["object_uuid", "dataset", "policy", "maintained_at"], rows)
    excluded = statement.excluded
    upsert = statement.on_conflict_do_update(
        index_elements=["object_uuid", "dataset"], set_={"policy": excluded.policy, "maintained_at": excluded.maintained_at}
    ).returning(col(CadenceStampRow.object_uuid))
    return await written_while_it_stands(session, upsert)
