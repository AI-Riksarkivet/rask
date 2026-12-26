"""The rows of the catalog's own database, schema `rask` (ADR 0230).

A model does not create its table: each must match what the revisions in `catalog.migrations` create.
"""

import uuid
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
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
    "HiddenBranchRow",
    "HiddenStep",
    "IdempotencyKeyRow",
    "IdempotencyState",
    "LabelDefinitionRow",
    "LabelRow",
    "PrincipalProfileRow",
    "PrincipalRow",
    "ProvenanceRow",
    "ProvenanceTableRow",
    "RoleRow",
    "TimerWindowRow",
]
#: The constraint that keeps a role's name unique in its project.
ROLE_NAME_IN_PROJECT: Final = "roles_project_name"

_GOVERNED_OBJECT: Final = f"{SCHEMA}.governed_objects.object_uuid"


class PrincipalRow(SQLModel, table=True):
    """A principal the estate admin offboarded. It is written once, and never updated or deleted."""

    __tablename__ = "principals"
    __table_args__ = ({"schema": SCHEMA},)

    principal: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The table's CHECK names the same two.
    kind: Literal["person", "service"] = Field(sa_column=Column(Text, nullable=False))
    deleted_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    deleted_by: str = Field(sa_column=Column(Text, nullable=False))


class PrincipalProfileRow(SQLModel, table=True):
    """What a principal's own verified token said of it. Only `GET /management/v1/me` writes it."""

    __tablename__ = "principal_profiles"
    __table_args__ = ({"schema": SCHEMA},)

    principal: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    display_name: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    email: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: Derived from the principal's identity provider. The table's CHECK names the same two.
    kind: Literal["person", "machine"] = Field(sa_column=Column(Text, nullable=False))
    first_seen: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    last_seen: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class RoleRow(SQLModel, table=True):
    """A project's role. Its uuid names its OpenFGA object, `role:<uuid>`."""

    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("project", "name", name=ROLE_NAME_IN_PROJECT), {"schema": SCHEMA})

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    #: With no cascade. A role's grants are revoked before its row goes, which deleting the row with the project would skip.
    project: str = Field(sa_column=Column(Text(collation="C"), ForeignKey(f"{SCHEMA}.projects.id", name="roles_project_fkey"), nullable=False))
    name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))
    created_by: str = Field(sa_column=Column(Text, nullable=False))
    #: `git` for a role declared in git, or `None` for one managed at the catalog's doors.
    managed_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))


class ContractRow(SQLModel, table=True):
    """A table's data contract, as its owner set it."""

    __tablename__ = "contracts"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    document: dict[str, Any] = Field(sa_column=Column(JSONB, nullable=False))
    #: Counts the row's changes, so that of two writes made at once only one lands. The contract's own version is in
    #: `document`.
    version: int = Field(sa_column=Column(BigInteger, nullable=False))
    set_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class DeclaredGrantRow(SQLModel, table=True):
    """A tuple git declares, recorded before it is written and deleted once it is revoked (ADR 0235).

    Each writer has a row of its own for a tuple and takes back only what it wrote.
    """

    __tablename__ = "declared_grants"
    __table_args__ = ({"schema": SCHEMA},)

    object: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    relation: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    grantee: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The writer: `converge` for the catalog's own declaration, `identity` for the declaring identity at a grant door.
    source: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: False when the tuple already existed, granted by somebody else. Revoking it then deletes this row and leaves the
    #: tuple.
    written: bool = Field(sa_column=Column(Boolean, nullable=False))


class ProvenanceRow(SQLModel, table=True):
    """One announced commit: the version it wrote, the run and author behind it, and its inputs (ADR 0231).

    It is written once, with the event the commit owes, and never changed.
    """

    __tablename__ = "provenance"
    __table_args__ = (
        Index("provenance_by_table_recorded", "table_uuid", "recorded_at", postgresql_include=["ref", "incarnation", "version"]),
        Index("provenance_by_author", "author", "table_uuid", postgresql_where=text("author IS NOT NULL")),
        {"schema": SCHEMA},
    )

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    #: The branch's name, or `''` for main.
    ref: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The branch's identifier, or `''` for main. A branch created again under the same name repeats version numbers.
    incarnation: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    version: int = Field(sa_column=Column(BigInteger, primary_key=True))
    operation: str = Field(sa_column=Column(Text, nullable=False))
    author: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    run_id: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    job_namespace: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    job: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    committed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    event_id: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    #: `[{uuid, version, branch?}]`, at most `catalog.core.run_context.MAX_INPUTS`.
    inputs: list[dict[str, Any]] = Field(sa_column=Column(JSONB, nullable=False))
    recorded_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


class ProvenanceTableRow(SQLModel, table=True):
    """Where a table named in provenance was last seen."""

    __tablename__ = "provenance_tables"
    __table_args__ = ({"schema": SCHEMA},)

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    location: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The last recorded name, answered only for a table that no longer exists. A standing table's name is read from its
    #: row.
    name: str = Field(sa_column=Column(Text, nullable=False))
    seen_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()))


#: The step a request owes a hidden branch. It is written before the store is touched and cleared after, so a step a
#: stopped request left can be finished.
type HiddenStep = Literal["hide", "restore", "purge"]


class HiddenBranchRow(SQLModel, table=True):
    """A deleted branch that can be restored until its deadline."""

    __tablename__ = "hidden_branches"
    __table_args__ = (
        Index("hidden_branches_due", "deadline", postgresql_where=text("owed_step IS NULL")),
        Index("hidden_branches_owed", "owed_since", postgresql_where=text("owed_step IS NOT NULL")),
        {"schema": SCHEMA},
    )

    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    name: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The table's location, which a rename does not change.
    location: str = Field(sa_column=Column(Text, nullable=False))
    #: The text of the branch's reference file, which a restore writes back unchanged.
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
    """A registered clone that is being ended, whose tags on its source tables must be released.

    It is written before the clone goes and deleted once the tags are released. The finish door completes one that a
    stopped request left, and takes it over first (`finishing_by`, `finishing_since`).
    """

    __tablename__ = "clone_endings"
    __table_args__ = ({"schema": SCHEMA},)

    #: The SHA-256 of the clone's decoded location, which names its tags.
    digest: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    #: The token of the request that wrote the row.
    filing: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    location: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    #: The clone's canonical table id when it was ended.
    holder: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    table_uuid: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    sources: list[str] = Field(sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    forget_record: bool = Field(sa_column=Column(Boolean, nullable=False))
    door: str = Field(sa_column=Column(Text, nullable=False))
    filed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))
    finishing_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    finishing_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class LabelDefinitionRow(SQLModel, table=True):
    """One label a project defines.

    A name that is deleted and defined again gets a new id, so labels attached before do not come back.
    """

    __tablename__ = "label_definitions"
    __table_args__ = (
        UniqueConstraint("project", "name", name="label_definitions_name"),
        UniqueConstraint("id", "project", name="label_definitions_of_project"),
        {"schema": SCHEMA},
    )

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    project: str = Field(sa_column=Column(Text(collation="C"), ForeignKey(f"{SCHEMA}.projects.id", ondelete="CASCADE"), nullable=False))
    name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    scope: list[str] = Field(sa_column=Column(ARRAY(Text(collation="C")), nullable=False))
    kind: str = Field(sa_column=Column(Text, nullable=False))
    allowed_values: list[str] | None = Field(default=None, sa_column=Column(ARRAY(Text), nullable=True))
    defined_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    defined_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))


class LabelRow(SQLModel, table=True):
    """A label one table or namespace carries."""

    __tablename__ = "labels"
    __table_args__ = (
        ForeignKeyConstraint(
            ["definition", "project"],
            [f"{SCHEMA}.label_definitions.id", f"{SCHEMA}.label_definitions.project"],
            name="labels_definition",
            ondelete="CASCADE",
        ),
        Index("labels_by_definition", "definition"),
        Index("labels_listing", "project", "kind", "object_uuid"),
        {"schema": SCHEMA},
    )

    object_uuid: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(_GOVERNED_OBJECT, ondelete="CASCADE"), primary_key=True))
    definition: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    #: The project of the definition.
    project: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    kind: str = Field(sa_column=Column(Text, nullable=False))
    #: `None` for a marker label.
    value: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: The object's name when the label was set. A listing uses it for a namespace, and reads a table's current name from
    #: the table's own row.
    object_name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    set_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    set_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()")))


class ErasureObligationRow(SQLModel, table=True):
    """An erasure the catalog accepted for one table (ADR 0163).

    It is the record of the request, so it outlives the table and nothing deletes it.
    """

    __tablename__ = "erasure_obligations"
    __table_args__ = (
        Index("erasure_obligations_open_on", "table_uuid", postgresql_where=text("state = 'open'")),
        Index("erasure_obligations_following", "follows", postgresql_where=text("follows IS NOT NULL")),
        Index("erasure_obligations_listing", "deadline", "id"),
        {"schema": SCHEMA},
    )

    id: uuid.UUID = Field(sa_column=Column(Uuid, primary_key=True))
    table_uuid: uuid.UUID = Field(sa_column=Column(Uuid, nullable=False))
    #: The table's name and location when the erasure was requested.
    table_name: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    location: str = Field(sa_column=Column(Text(collation="C"), nullable=False))
    #: `None` once released.
    predicate_digest: str | None = Field(default=None, sa_column=Column(Text(collation="C"), nullable=True))
    retain_days: int = Field(sa_column=Column(Integer, nullable=False))
    refs: dict[str, int] = Field(sa_column=Column(JSONB, nullable=False))
    requested_by: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    requested_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    deadline: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    follows: uuid.UUID | None = Field(default=None, sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.erasure_obligations.id"), nullable=True))
    state: Literal["open", "released"] = Field(sa_column=Column(Text, nullable=False))
    verified_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    open_surfaces: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    released_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    release: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))
    late_derived: list[uuid.UUID] = Field(default_factory=list, sa_column=Column(ARRAY(Uuid), nullable=False))


class ErasureReleaseRow(SQLModel, table=True):
    """The scheduled release of the tags and branches that still pin erased data.

    It is written in the transaction that releases its obligation and deleted once its refs are released. A replica
    claims it (`claimed_by`, `claimed_since`) before it acts.
    """

    __tablename__ = "erasure_releases"
    __table_args__ = (
        Index("erasure_releases_due", "due_at", "obligation"),
        Index("erasure_releases_of_table", "table_uuid"),
        {"schema": SCHEMA},
    )

    obligation: uuid.UUID = Field(sa_column=Column(Uuid, ForeignKey(f"{SCHEMA}.erasure_obligations.id", ondelete="CASCADE"), primary_key=True))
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
    attempted_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class TimerWindowRow(SQLModel, table=True):
    """The last window of a timer that a replica claimed (`catalog.services.timer_windows`)."""

    __tablename__ = "timer_windows"
    __table_args__ = ({"schema": SCHEMA},)

    timer: str = Field(sa_column=Column(Text(collation="C"), primary_key=True))
    window_start: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    claimed_by: str = Field(sa_column=Column(Text, nullable=False))
    claimed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


#: `released` is a key a refused request gave back, and `done` one that keeps its answer.
type IdempotencyState = Literal["in_progress", "released", "done"]


class IdempotencyKeyRow(SQLModel, table=True):
    """An `Idempotency-Key`, with the attempt that holds it or the answer it keeps (`catalog.services.idempotency_records`)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (Index("idempotency_keys_expiry", "expires_at"), {"schema": SCHEMA})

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
