"""Maintenance policies (#50, ADR 0230): the catalog↔maintenance contract, so it lives in lakehouse. The catalog writes a
policy (its owner-gated doors, and its provenance namespace's boot step) and maintenance reads the one that governs a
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
maintenance; maintenance records that stamp under ``_policies/state/<table uuid>/`` on the control root, which the table's
ending ends). The stamps' IO is blocking; callers threadpool it.
"""

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Column, DateTime, Text, and_, func, or_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Field as RowField
from sqlmodel import SQLModel, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from lakehouse.database import SCHEMA
from lakehouse.records import control_prefixes, warehouse_records
from lakehouse.records.record_store import UnreadableRecordError, put_record, read_record, record_key
from lakehouse.storage import stored_objects
from lakehouse.storage.options import StorageOptions, on_s3
from lakehouse.storage.uri import split_s3_uri


__all__ = [
    "PREFIX",
    "STATE_PREFIX",
    "CadenceStamp",
    "PolicyKind",
    "PolicyRecord",
    "PolicyRow",
    "PolicySettings",
    "UnreadableBucketClaimError",
    "cadence_key",
    "end_table_state",
    "governing_policy",
    "policy_project",
    "policy_record",
    "read_state",
    "resolve_policy",
    "write_state",
]


log = logging.getLogger(__name__)

#: The control-root prefix maintenance's cadence stamps live under (:data:`STATE_PREFIX`).
PREFIX: Final = control_prefixes.POLICIES


#: What a policy governs: one table, a namespace and every table under it, or a project's buckets.
type PolicyKind = Literal["table", "namespace", "project"]

#: The kinds whose rows are keyed by the object's uuid; a project's is keyed by its id.
_UUID_KEYED_KINDS: Final = frozenset({"table", "namespace"})


class UnreadableBucketClaimError(UnreadableRecordError):
    """Raised when the claim on a table's bucket, which names the project whose policy may govern the table, is there and
    cannot be read as one: the project's policy may be a legal hold, so nothing that would reclaim the table's history
    may be decided, and no later read changes it until the claim is written again."""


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


def policy_project(claims_root: str, storage_options: StorageOptions, location: str) -> tuple[str, str | None]:
    """The bucket the table at ``location`` is in, and the project the claim on that bucket names: the one whose policy may
    govern the table; ``None`` where no warehouse took the bucket or the location is on no bucket. The claim is the one the
    catalog wrote, under ``claims_root``, when a warehouse first took the bucket.

    Raises:
        UnreadableBucketClaimError: The claim is there and cannot be read as one, so which project's policy governs is unknown.
        OSError: The store failed the read.
    """
    bucket = split_s3_uri(location)[0] if on_s3(location) else ""
    if not bucket:
        return bucket, None
    try:
        return bucket, warehouse_records.bucket_project(claims_root, storage_options, bucket)
    except ValueError as exc:
        raise UnreadableBucketClaimError(
            f"the claim on bucket {bucket!r}, which names the project whose policy may govern its tables, cannot be read: {exc}"
        ) from exc


async def governing_policy(session: AsyncSession, *, table_uuid: str, namespace_uuids: Sequence[str], bucket: str, project: str | None) -> PolicyRecord | None:
    """The policy governing the table ``table_uuid`` names, in one query: the table's own row, else the nearest namespace's
    in ``namespace_uuids`` (outermost first), else the row of ``project``, the project the claim on the table's ``bucket``
    names (:func:`policy_project`), where that row names the bucket; ``None`` for the global defaults. The precedence is
    :func:`resolve_policy`'s; the project level differs only where several project rows name one bucket, which
    :func:`resolve_policy` refuses to choose between and the claim, written once by the warehouse that took the bucket,
    settles.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        InternalError: The database refused the read.
    """
    wanted = [and_(col(PolicyRow.kind) == "table", col(PolicyRow.key) == table_uuid)]
    if namespace_uuids:
        wanted.append(and_(col(PolicyRow.kind) == "namespace", col(PolicyRow.key).in_(list(namespace_uuids))))
    if project is not None:
        wanted.append(and_(col(PolicyRow.kind) == "project", col(PolicyRow.key) == project))
    rows = {(row.kind, row.key): row for row in await session.exec(select(PolicyRow).where(or_(*wanted)))}
    if (own := rows.get(("table", table_uuid))) is not None:
        return policy_record(own)
    for namespace_uuid in reversed(namespace_uuids):
        if (nearest := rows.get(("namespace", namespace_uuid))) is not None:
            return policy_record(nearest)
    tenant = rows.get(("project", project)) if project is not None else None
    return policy_record(tenant) if tenant is not None and bucket in tenant.buckets else None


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


#: Maintenance's and the event lane's stamps, one directory per table uuid ([[LH-562]]), so a table's ending ends them all
#: (:func:`end_table_state`, at the control root, which is the policy root the stamps are written at, as the policy
#: records the catalog writes there already require) and none outlives the table it paced. A table registered later at
#: the same location holds another uuid and starts unstamped.
STATE_PREFIX: Final = f"{PREFIX}/state"


def _table_state(table_uuid: str) -> str:
    return f"{STATE_PREFIX}/{table_uuid}"


def cadence_key(table_uuid: str, uri: str) -> str:
    """The key of the cadence stamp of the dataset ``uri`` of the table ``table_uuid``."""
    # Per DATASET: a branch is a dataset of its own under its table's uuid, and a shared stamp would let one ref's pass
    # starve the others until the interval elapsed (audit 2026-07-16).
    return record_key(_table_state(table_uuid), "cadence", uri)


class CadenceStamp(BaseModel):
    """When a pass last maintained one dataset, and the policy it ran under."""

    model_config = ConfigDict(frozen=True)

    #: The policy the pass ran under, as ``<kind>:<key>``.
    policy: str
    #: The pass's clock. It carries its offset, so it compares with every other reading of the pass's clock.
    last_maintained_at: AwareDatetime

    @classmethod
    def under(cls, record: PolicyRecord, at: datetime) -> CadenceStamp:
        """The stamp of a pass at ``at`` under the policy ``record``."""
        return cls(policy=f"{record.kind}:{record.key}", last_maintained_at=at)


def read_state(control_root: str, storage_options: StorageOptions, record: PolicyRecord, *, table_uuid: str, uri: str) -> datetime | None:
    """When a pass last maintained the dataset ``uri`` of the table ``table_uuid`` under the policy ``record``, or
    ``None``. A stamp taken under another policy paces nothing: the policy that governs now has not maintained the
    dataset yet. Neither does a stamp that cannot be read as a time with its offset: an absent stamp maintains, and one
    this reading refused would otherwise silence maintenance for as long as it stood.

    Raises:
        OSError: The store failed the read.
    """
    key = cadence_key(table_uuid, uri)
    try:
        held = read_record(control_root, storage_options, key)
        if held is None:
            return None
        stamp = CadenceStamp.model_validate(held)
    except ValueError:
        log.warning("maintenance_policy_state_malformed", extra={"key": key})
        return None
    return stamp.last_maintained_at if stamp == CadenceStamp.under(record, stamp.last_maintained_at) else None


def write_state(control_root: str, storage_options: StorageOptions, record: PolicyRecord, *, table_uuid: str, uri: str, at: datetime) -> None:
    """Persist a pass's stamp for one dataset under the policy ``record`` (overwrite).

    Raises:
        pydantic.ValidationError: ``at`` carries no offset.
    """
    put_record(control_root, storage_options, cadence_key(table_uuid, uri), record=CadenceStamp.under(record, at).model_dump(mode="json"))


def end_table_state(control_root: str, storage_options: StorageOptions, table_uuid: str) -> bool:
    """Delete every stamp the table ``table_uuid`` holds; whether any existed. Writes no directory marker
    (:func:`stored_objects.delete_objects`), since maintenance, which ends a purged table's records, may put none here."""
    listed = stored_objects.list_under(f"{control_root.rstrip('/')}/{_table_state(table_uuid)}", storage_options)
    stored_objects.delete_objects(control_root, storage_options, [stored.path for stored in listed])
    return bool(listed)
