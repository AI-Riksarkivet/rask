"""The catalog's rows in its own database, schema ``rask`` (ADR 0230): one table model a table, shaped as its migration
in ``catalog.migrations`` creates it."""

import uuid
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Identity, Integer, Text, UniqueConstraint, Uuid, func, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Field, SQLModel

from lakehouse.database import SCHEMA


__all__ = [
    "ROLE_NAME_IN_PROJECT",
    "CloneEndingRow",
    "ContractRow",
    "DeclaredGrantRow",
    "ErasureObligationRow",
    "ErasureReleaseRow",
    "EventOwedRow",
    "EventState",
    "EventTopic",
    "HiddenBranchRow",
    "HiddenStep",
    "IdempotencyKeyRow",
    "IdempotencyState",
    "LabelDefinitionRow",
    "LabelRow",
    "PrincipalRow",
    "ProvenanceLinkRow",
    "ProvenanceRow",
    "ProvenanceTableRow",
    "RoleRow",
    "TimerWindowRow",
]
#: The constraint holding a role's name unique in its project.
ROLE_NAME_IN_PROJECT: Final = "roles_project_name"


class PrincipalRow(SQLModel, table=True):
    """A principal the estate admin offboarded: written once by the offboarding door, never updated or deleted, so it
    carries no ``updated_at``. ``deleted_at`` is the database's clock (``DEFAULT now()``), read back with the insert."""

    __tablename__ = "principals"
    __table_args__ = ({"schema": SCHEMA},)

    principal: str = Field(sa_column=Column(Text, primary_key=True))
    #: Held to these two by the table's CHECK as well.
    kind: Literal["person", "service"] = Field(sa_column=Column(Text, nullable=False))
    deleted_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    deleted_by: str = Field(sa_column=Column(Text, nullable=False))


class RoleRow(SQLModel, table=True):
    """A project's standing role: inserted by the role door, deleted by the role's ending, never updated. Its uuid is its
    OpenFGA object (``role:<uuid>``); its name is unique in its project (:data:`ROLE_NAME_IN_PROJECT`), so of two creates
    of one name the database admits one. ``created_at`` is the database's clock, read back with the insert."""

    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("project", "name", name=ROLE_NAME_IN_PROJECT), {"schema": SCHEMA})

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    project: str = Field(sa_column=Column(Text, nullable=False))
    name: str = Field(sa_column=Column(Text, nullable=False))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    created_by: str = Field(sa_column=Column(Text, nullable=False))


class ContractRow(SQLModel, table=True):
    """The data contract a table holds (ADR 0212): its ODCS document as its owner set it, inserted by the first set,
    replaced by each later one, deleted by the contract's delete door and by the table's ending. ``version`` is the
    row's own compare: a set reads it and replaces the row only while it is still the one it read, so of two sets at once
    one lands (it is no part of the document, whose own ``version`` is the contract's semver)."""

    __tablename__ = "contracts"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    document: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    version: int = Field(sa_column=Column(BigInteger, nullable=False))
    set_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class DeclaredGrantRow(SQLModel, table=True):
    """A tuple the declaration converge wrote, recorded before it wrote it and removed once it revoked it (ADR 0206): the
    whole row is its identity, so a second record of one tuple is the first. A tuple of the same shape made at a door has
    no row, so the converge never takes it back."""

    __tablename__ = "declared_grants"
    __table_args__ = ({"schema": SCHEMA},)

    object: str = Field(sa_column=Column(Text, primary_key=True))
    relation: str = Field(sa_column=Column(Text, primary_key=True))
    grantee: str = Field(sa_column=Column(Text, primary_key=True))


#: Where an event owed is published: the control topic, or the lineage topic.
type EventTopic = Literal["control", "lineage"]
#: Where an event owed stands: written with a change still to be made (``intended``), owed to the bus, taken by it
#: (``sent``), or one the bus can never take (``refused``).
type EventState = Literal["intended", "owed", "sent", "refused"]


class EventOwedRow(SQLModel, table=True):
    """One event the catalog owes the bus (ADR 0230 §7), written in the transaction of the change it announces and
    relayed until the bus takes it (`catalog.services.events_owed`). Its ``body`` is the signed envelope exactly as it is
    published, so a relay sends it verbatim and nothing that can insert a row can make it a signed event."""

    __tablename__ = "events_owed"
    __table_args__ = ({"schema": SCHEMA},)

    event_id: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The order rows were written in, which the relay reads them by; assigned by the database.
    seq: int | None = Field(default=None, sa_column=Column(BigInteger, Identity(always=True), nullable=False))
    topic: EventTopic = Field(sa_column=Column(Text, nullable=False))
    body: str = Field(sa_column=Column(Text, nullable=False))
    state: EventState = Field(sa_column=Column(Text, nullable=False))
    #: The events one door wrote for one change it has still to make.
    filing: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    #: What a judge reads to tell whether an ``intended`` change landed.
    evidence: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    #: When the row became owed: when it was written, or when a refused row was asked for again.
    owed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    settled_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    refusal: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class ProvenanceRow(SQLModel, table=True):
    """One commit a catalog door or the commit reconcile announced (ADR 0231): the run, job and author behind it, the
    table, ref and version it wrote, and each input table at its version. Written once, with the event the commit owes,
    and never changed (`catalog.services.provenance`)."""

    __tablename__ = "provenance"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    #: ``''`` is main, else the branch's name.
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: ``''`` on main, else the branch's identifier: a branch created again under its name numbers its versions again.
    incarnation: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, primary_key=True))
    operation: str = Field(sa_column=Column(Text, nullable=False))
    author: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    run_id: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    job_namespace: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    job: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    committed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    event_id: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: ``[{uuid, version, branch?}]``, at most `catalog.core.run_context.MAX_INPUTS`.
    inputs: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class ProvenanceLinkRow(SQLModel, table=True):
    """That one table was written from another, confirmed by a commit or a clone's registration and never deleted: what a
    walk upstream or downstream reads. ``last_*`` name the newest commit that declared it, the key of its
    :class:`ProvenanceRow`; all four are ``None`` for a clone's link."""

    __tablename__ = "provenance_links"
    __table_args__ = ({"schema": SCHEMA},)

    out_table: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    in_table: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    first_declared_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    last_ref: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    last_incarnation: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    last_version: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    last_committed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class ProvenanceTableRow(SQLModel, table=True):
    """Where a table named in provenance was last seen: its location, whose claim answers its name now, and the name it
    was last recorded under, which a table that no longer stands is answered by."""

    __tablename__ = "provenance_tables"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    location: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    name: str = Field(sa_column=Column(Text, nullable=False))
    seen_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


#: The step a request owes a hidden branch's row: written before the store is touched, cleared or the row deleted after.
type HiddenStep = Literal["hide", "restore", "purge"]


class HiddenBranchRow(SQLModel, table=True):
    """A branch a recoverable delete keeps hidden until its deadline, a child of its table's row in
    ``rask.governed_objects`` ([[LH-619]]): the table's ending deletes it with that row."""

    __tablename__ = "hidden_branches"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    name: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The table's own location, which the deadline's delete opens: a rename moves a name and never a location.
    location: str = Field(sa_column=Column(Text, nullable=False))
    #: The reference file's own text, which a restore writes back unchanged.
    reference: str = Field(sa_column=Column(Text, nullable=False))
    parent_branch: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    parent_version: int = Field(sa_column=Column(BigInteger, nullable=False))
    identifier: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    tag: str = Field(sa_column=Column(Text, nullable=False))
    dropped_by: str = Field(sa_column=Column(Text, nullable=False))
    dropped_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    deadline: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    owed_step: HiddenStep | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owed_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    owed_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class CloneEndingRow(SQLModel, table=True):
    """The end of a registered clone, written by the door that ends it before the clone goes and deleted once its tags on
    its sources are released (ADR 0198 §1): one a door left is finished by the finish door, which takes it over first
    (``finishing_by``, ``finishing_since``) and deletes it last. ``filed_at`` is the database's clock at the filing."""

    __tablename__ = "clone_endings"
    __table_args__ = ({"schema": SCHEMA},)

    #: The SHA-256 of the clone's decoded location, under which its tags and claim are named.
    digest: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The filing request's token.
    filing: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    location: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    #: The clone's canonical table id when its door ended it.
    holder: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    table_uuid: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    sources: list[str] = Field(sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    forget_record: bool = Field(sa_column=Column(Boolean, nullable=False))
    door: str = Field(sa_column=Column(Text, nullable=False))
    filed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))
    finishing_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    finishing_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class LabelDefinitionRow(SQLModel, table=True):
    """One label a project defines (ADR 0211), deleted with its project's row. Its id is minted at the first definition and
    kept while the name stands; a name defined again is another definition, which no label attached before carries."""

    __tablename__ = "label_definitions"
    __table_args__ = ({"schema": SCHEMA},)

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    project: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    scope: list[str] = Field(sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    kind: str = Field(sa_column=Column(Text, nullable=False))
    allowed_values: list[str] | None = Field(default=None, sa_column=Column(ARRAY(Text), nullable=True))
    defined_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    defined_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))


class LabelRow(SQLModel, table=True):
    """A label one table or namespace carries, under its object's row and its definition's: either's end deletes it."""

    __tablename__ = "labels"
    __table_args__ = ({"schema": SCHEMA},)

    object_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    definition: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    #: The definition's project, which the listing reads a project's labels by.
    project: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    kind: str = Field(sa_column=Column(Text, nullable=False))
    #: ``None`` for a marker.
    value: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The object's name when the label was set: a namespace is named by it, a table by its own row's name now.
    object_name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    set_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))


class ErasureObligationRow(SQLModel, table=True):
    """An erasure the catalog accepted for one table (ADR 0163), kept past the table's end as the record of a request:
    no row is its parent, and nothing deletes it."""

    __tablename__ = "erasure_obligations"
    __table_args__ = ({"schema": SCHEMA},)

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, nullable=False))
    #: The table's name and dataset root when the erasure was asked of it.
    table_name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    location: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    #: ``None`` once released.
    predicate_digest: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    retain_days: int = Field(sa_column=Column(Integer, nullable=False))
    refs: dict[str, int] = Field(sa_column=Column(JSONB, nullable=False))
    requested_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    requested_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    deadline: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    follows: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    state: Literal["open", "released"] = Field(sa_column=Column(Text, nullable=False))
    verified_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    open_surfaces: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    released_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    release: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    late_derived: list[uuid.UUID] = Field(default_factory=list, sa_column=Column(ARRAY(Uuid), nullable=False))


class ErasureReleaseRow(SQLModel, table=True):
    """The release of what pins an erasure's residual (ADR 0138), under its obligation's row, written in the transaction
    that releases the obligation and deleted once its refs are released. A tick takes it over (``claimed_by``,
    ``claimed_since``, the database's clock) before it acts."""

    __tablename__ = "erasure_releases"
    __table_args__ = ({"schema": SCHEMA},)

    obligation: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, nullable=False))
    table_name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    location: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    requested_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    notified: list[str] = Field(sa_column=Column(ARRAY(Text), nullable=False))
    refs: list[str] = Field(sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    due_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    phase: Literal["pending", "deleting", "recreating"] = Field(default="pending", sa_column=Column(Text, nullable=False))
    tags: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    plan: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    last_error: str = Field(default="", sa_column=Column(Text, nullable=False))
    claimed_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    claimed_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class TimerWindowRow(SQLModel, table=True):
    """The window a fixed timer last claimed, and which replica claimed it (`catalog.services.timer_windows`)."""

    __tablename__ = "timer_windows"
    __table_args__ = ({"schema": SCHEMA},)

    timer: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    window_start: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    claimed_by: str = Field(sa_column=Column(Text, nullable=False))
    claimed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


#: Where an attempt left an `Idempotency-Key`: held, given back by a refusal, or answered.
type IdempotencyState = Literal["in_progress", "released", "done"]


class IdempotencyKeyRow(SQLModel, table=True):
    """An `Idempotency-Key`, its binding, the attempt that holds it or the answer it keeps (`catalog.services.idempotency_records`)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = ({"schema": SCHEMA},)

    scope: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    key: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    endpoint: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    target: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    digest: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    state: IdempotencyState = Field(sa_column=Column(Text, nullable=False))
    attempt: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    held_until: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    captured: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    intent: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    status: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    body: Any = Field(default=None, sa_column=Column(JSONB, nullable=True))
    planned_versions: list[int] = Field(default_factory=list, sa_column=Column(ARRAY(BigInteger), nullable=False, server_default="{}"))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
