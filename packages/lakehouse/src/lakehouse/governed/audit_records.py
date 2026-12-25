"""The audit record of each action: the fields it carries, their types and what they mean.

`lakehouse.governed.audit` holds every record it writes against these models, and `docs/audit-records.schema.json` is
generated from them (`make audit-schema`), so a class docstring and a field description here are published text.
"""

from enum import StrEnum
from typing import Annotated, Any, Final, Literal, get_args, override

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue, models_json_schema
from pydantic_core import core_schema


#: The record's format, on every record as `audit.format`. A renamed, retyped or dropped field is a new major format, and
#: a field added to every record a new minor one.
type AuditFormat = Literal["2.2"]
AUDIT_FORMAT: Final[AuditFormat] = "2.2"


class AuditOutcome(StrEnum):
    """An authorization verdict, or how an action ended."""

    ALLOW = "allow"
    DENY = "deny"
    SUCCESS = "success"
    FAILURE = "failure"


class AuditAction(StrEnum):
    """Every action a lakehouse service records.

    A verdict on one object is `AUTHZ`, with the relation it decided in `audit.relation`, or in `audit.any_of` every relation
    asked of a caller refused for holding none of several. A listing that judges its own candidates records one
    `AUTHZ_LISTING` per page, with how many it judged and how many it served.
    """

    AUTHN = "authn"
    AUTHZ = "authz"
    AUTHZ_DECISION = "authz_decision"
    AUTHZ_LISTING = "authz_listing"
    READ_DATA = "read_data"
    VEND_CREDENTIALS = "vend_credentials"
    COMMIT_VERSION = "commit_version"
    COMMIT_VERSION_ANNOUNCED = "commit_version_announced"
    WRITE_JUDGE = "write_judge"
    EVENT_STREAM_OPENED = "event_stream_opened"
    LIST_PROJECTS = "list_projects"
    ACCESS_GRANT = "access_grant"
    ACCESS_REVOKE = "access_revoke"
    ACCESS_REVIEW = "access_review"
    ACCESS_SIMULATE = "access_simulate"
    ACCESS_SIMULATE_HYPOTHETICAL = "access_simulate_hypothetical"
    ACCESS_GRAPH = "access_graph"
    ACCESS_TUPLES_READ = "access_tuples_read"
    ACCESS_TUPLE_WRITE = "access_tuple_write"
    ACCESS_TUPLE_DELETE = "access_tuple_delete"
    ACCESS_LIST_OBJECTS = "access_list_objects"
    ACCESS_LIST_USERS = "access_list_users"
    ACCESS_EXPAND = "access_expand"
    MANAGED_ACCESS_SET = "managed_access_set"
    PROJECT_CREATE = "project_create"
    PROJECT_MEMBER_GRANT = "project_member_grant"
    PROJECT_MEMBER_REVOKE = "project_member_revoke"
    PRINCIPAL_DELETE = "principal_delete"
    PRINCIPAL_SEARCH = "principal_search"
    PRINCIPAL_NAMES = "principal_names"
    ROLE_CREATE = "role_create"
    ROLE_UPDATE = "role_update"
    ROLE_DELETE = "role_delete"
    ROLE_ASSIGN = "role_assign"
    ROLE_UNASSIGN = "role_unassign"
    ROLE_OWNER_ADD = "role_owner_add"
    ROLE_OWNER_REMOVE = "role_owner_remove"
    ERASURE_OBLIGATION_RECORDED = "erasure_obligation_recorded"
    ERASURE_REF_OBLIGED = "erasure_ref_obliged"
    ERASURE_HIDDEN_BRANCH_PURGED = "erasure_hidden_branch_purged"
    DEREGISTER_HIDDEN_BRANCH_PURGED = "deregister_hidden_branch_purged"
    ERASURE_OBLIGATION_VERIFIED = "erasure_obligation_verified"
    EXPIRE_VERSIONS = "expire_versions"
    CLONE_ENDING_FINISH = "clone_ending_finish"
    TRASH_RELEASE = "trash_release"
    TRASH_END = "trash_end"
    EVENTS_OWED_RETRY = "events_owed_retry"
    EVENTS_OWED_END = "events_owed_end"
    #: An earlier attempt's answer given again under its idempotency key: nothing ran.
    IDEMPOTENT_REPLAY = "idempotent_replay"


type Reason = Annotated[str, Field(description="Why the action ended as it did, or which path led to it.")]
type Relation = Annotated[str, Field(description="The relation of the authorization model that was asked, granted or taken back.")]
type AnyOf = Annotated[
    str,
    Field(
        description=(
            "In a refusal, the relations asked where any one of several would have admitted: each as `<relation>@<object>`, separated by commas. "
            "A type alone stands for any object of it. `audit.relation` is then absent."
        )
    ),
]
type Grantee = Annotated[str, Field(description="Whom the grant or the question is about: a principal, or a role's members.")]
type TableName = Annotated[str, Field(description="The table's name when the record was made.")]
type NamespaceName = Annotated[str, Field(description="The namespace's name when the record was made.")]
type Delivered = Annotated[int, Field(description="How many entries were answered.")]
type Truncated = Annotated[bool, Field(description="Whether the answer may be missing entries.")]
type Obligation = Annotated[str, Field(description="The id of the erasure obligation.")]
type Branch = Annotated[str, Field(description="The branch; absent for main.")]
type ProjectId = Annotated[str, Field(description="The project the role belongs to.")]
type Changed = Annotated[Literal["nothing"], Field(description="Present when the grant already was as asked.")]


class AuditRecord(BaseModel):
    """What every audit record carries. A field with no value is left out."""

    model_config = ConfigDict(extra="forbid", strict=True, alias_generator=lambda name: f"audit.{name}")

    format: Annotated[AuditFormat, Field(description="The version of this format.")]
    id: Annotated[str, Field(description="This record's own id, a UUIDv7: a record delivered twice has it twice.", json_schema_extra={"format": "uuid"})]
    outcome: Annotated[AuditOutcome, Field(description="The verdict, or how the action ended.", strict=False)]
    trace_id: Annotated[str, Field(description="The W3C trace id of the request, or `-` outside one.")]
    route: Annotated[str, Field(description="The endpoint's method and path template, or `-` before the request was routed and outside one.")]
    subject: Annotated[str, Field(description="The principal that acted, empty when nobody was authenticated.")]
    resource: Annotated[str, Field(description="The object acted on, as its grants name it, empty when the action has none.")]


class Authn(AuditRecord):
    """A request was authenticated, or refused for its token."""

    action: Literal[AuditAction.AUTHN]
    reason: Reason | None = None


class Authz(AuditRecord):
    """A request, or a named part of a batch, was admitted or refused for what its caller may do.

    A refusal on another ground leaves no record, and neither does a check whose "no" refused nothing.
    """

    action: Literal[AuditAction.AUTHZ]
    relation: Relation | None = None
    any_of: AnyOf | None = None
    reason: Reason | None = None
    table: TableName | None = None
    namespace: NamespaceName | None = None
    grantee: Grantee | None = None
    granted_relation: Annotated[str, Field(description="The relation a refused grant to oneself asked for.")] | None = None
    decided_on: Annotated[str, Field(description="The object the relation was asked on, where that is not the resource.")] | None = None
    on: Annotated[str, Field(description="The project the request is about, where the resource is the estate root.")] | None = None
    suffix: Annotated[str, Field(description="The path's action, where no relation is declared for the route.")] | None = None


class AuthzDecision(AuditRecord):
    """A service asked what a principal may do, or who holds a role or a project."""

    action: Literal[AuditAction.AUTHZ_DECISION]
    relation: Relation
    reason: Reason | None = None
    grantee: Grantee | None = None
    objects: Annotated[str, Field(description="The objects asked about, comma-separated.")] | None = None
    tables: Annotated[str, Field(description="The table names asked about, comma-separated.")] | None = None
    allowed: Annotated[str, Field(description="The objects and table names answered as allowed, comma-separated.")] | None = None
    outside_scope: Annotated[str, Field(description="The objects the asker may not be answered about, comma-separated.")] | None = None
    users: Annotated[str, Field(description="The principals answered, comma-separated.")] | None = None
    delivered: Delivered | None = None
    truncated: Truncated | None = None


class AuthzListing(AuditRecord):
    """One page of a listing was judged object by object."""

    action: Literal[AuditAction.AUTHZ_LISTING]
    relation: Relation
    reason: Reason | None = None
    judged: Annotated[int, Field(description="How many objects were judged for the page.")] | None = None
    served: Annotated[int, Field(description="How many of them the page holds.")] | None = None


class ReadData(AuditRecord):
    """Rows, a count, a query plan or a blob of a table were read through the catalog."""

    action: Literal[AuditAction.READ_DATA]
    table: TableName
    columns: Annotated[str, Field(description="The columns read, comma-separated, or `all`.")]
    version: Annotated[int, Field(description="The table version read; absent when the request named none and none was resolved.")] | None = None
    row: Annotated[int, Field(description="The row the blob was read from.")] | None = None
    offset: Annotated[int, Field(description="The first byte of the blob that was read.")] | None = None
    length: Annotated[int, Field(description="How many bytes of the blob were read.")] | None = None
    change_kind: Annotated[str, Field(description="Which changes were read: inserted, updated or deleted rows.")] | None = None


class VendCredentials(AuditRecord):
    """A credential of the object store was given out."""

    action: Literal[AuditAction.VEND_CREDENTIALS]
    tier: Annotated[Literal["read", "write", "maintain", "reclaim"], Field(description="What the credential may do.")]
    door: Annotated[str, Field(description="The operation that gave it out.")]


class CommitVersion(AuditRecord):
    """A table version that a client staged was committed."""

    action: Literal[AuditAction.COMMIT_VERSION]
    table: TableName
    version: Annotated[int, Field(description="The version committed.")]
    operation: Annotated[str, Field(description="The Lance operation of its transaction.")]
    branch: Branch | None = None


class CommitVersionAnnounced(AuditRecord):
    """A commit whose announcement was lost was announced."""

    action: Literal[AuditAction.COMMIT_VERSION_ANNOUNCED]
    table: TableName
    version: Annotated[int, Field(description="The version announced.")]
    operation: Annotated[str, Field(description="The Lance operation of its transaction.")]
    branch: Branch | None = None


class WriteJudge(AuditRecord):
    """A write was held to the run rule of its namespaces."""

    action: Literal[AuditAction.WRITE_JUDGE]
    op: Annotated[str, Field(description="The operation judged.")]
    requires_run: Annotated[
        Literal["true", "false"], Field(description="Whether the write had to name a run; false for a write that adds no data to its namespace.")
    ]


class EventStreamOpened(AuditRecord):
    """Events were read from the control feed or the commit feed."""

    action: Literal[AuditAction.EVENT_STREAM_OPENED]
    delivered: Delivered
    reset: Annotated[bool, Field(description="Whether the reader's cursor was too old, so that it may have missed events.")]
    door: Annotated[str, Field(description="The feed; absent for the control feed.")] | None = None


class ListProjects(AuditRecord):
    """The list of projects could not be authorized."""

    action: Literal[AuditAction.LIST_PROJECTS]
    reason: Reason


class AccessGrant(AuditRecord):
    """A role or permission was granted on an object."""

    action: Literal[AuditAction.ACCESS_GRANT]
    grantee: Grantee
    relation: Relation
    reason: Reason | None = None
    changed: Changed | None = None


class AccessRevoke(AuditRecord):
    """A role or permission on an object was taken back."""

    action: Literal[AuditAction.ACCESS_REVOKE]
    grantee: Grantee
    relation: Relation
    reason: Reason | None = None
    changed: Changed | None = None
    removed: Annotated[int, Field(description="How many grants went, where every one on the object did.")] | None = None


class AccessReview(AuditRecord):
    """Who holds what on an object, or beneath it, was read."""

    action: Literal[AuditAction.ACCESS_REVIEW]
    reason: Reason | None = None
    grantee: Grantee | None = None
    delivered: Delivered | None = None


class AccessSimulate(AuditRecord):
    """Whether a principal holds a relation on an object was asked."""

    action: Literal[AuditAction.ACCESS_SIMULATE]
    grantee: Grantee
    relation: Relation
    reason: Reason | None = None
    allowed: Annotated[bool, Field(description="The answer.")] | None = None


class AccessSimulateHypothetical(AuditRecord):
    """Whether a principal would hold a relation with more grants than there are was asked."""

    action: Literal[AuditAction.ACCESS_SIMULATE_HYPOTHETICAL]
    grantee: Grantee
    relation: Relation
    reason: Reason | None = None
    allowed: Annotated[bool, Field(description="The answer.")] | None = None
    hypotheticals: Annotated[int, Field(description="How many grants were supposed.")] | None = None


class AccessGraph(AuditRecord):
    """The grants that lead to an object were read as a graph."""

    action: Literal[AuditAction.ACCESS_GRAPH]
    reason: Reason | None = None


class AccessTuplesRead(AuditRecord):
    """Stored authorization tuples were read."""

    action: Literal[AuditAction.ACCESS_TUPLES_READ]
    reason: Reason | None = None
    delivered: Delivered | None = None


class AccessTupleWrite(AuditRecord):
    """An authorization tuple was written."""

    action: Literal[AuditAction.ACCESS_TUPLE_WRITE]
    grantee: Grantee
    relation: Relation
    origin: Annotated[str, Field(description="What wrote it.")] | None = None
    changed: Changed | None = None


class AccessTupleDelete(AuditRecord):
    """An authorization tuple was deleted."""

    action: Literal[AuditAction.ACCESS_TUPLE_DELETE]
    grantee: Grantee
    relation: Relation
    origin: Annotated[str, Field(description="What deleted it.")] | None = None
    reason: Reason | None = None
    changed: Changed | None = None


class AccessListObjects(AuditRecord):
    """The objects a principal holds a relation on were listed."""

    action: Literal[AuditAction.ACCESS_LIST_OBJECTS]
    reason: Reason | None = None
    grantee: Grantee | None = None
    relation: Relation | None = None
    delivered: Delivered | None = None
    truncated: Truncated | None = None


class AccessListUsers(AuditRecord):
    """The principals that hold a relation on an object were listed."""

    action: Literal[AuditAction.ACCESS_LIST_USERS]
    reason: Reason | None = None
    relation: Relation | None = None
    delivered: Delivered | None = None


class AccessExpand(AuditRecord):
    """How a relation on an object is reached was read."""

    action: Literal[AuditAction.ACCESS_EXPAND]
    reason: Reason | None = None
    relation: Relation | None = None
    depth: Annotated[int, Field(description="How many steps were followed.")] | None = None


class ManagedAccessSet(AuditRecord):
    """Managed access was switched on a warehouse or a namespace."""

    action: Literal[AuditAction.MANAGED_ACCESS_SET]
    enabled: Annotated[bool, Field(description="Whether it is on now.")]


class ProjectCreate(AuditRecord):
    """A project was created."""

    action: Literal[AuditAction.PROJECT_CREATE]
    reason: Reason


class ProjectMemberGrant(AuditRecord):
    """A principal was made a member or an administrator of a project."""

    action: Literal[AuditAction.PROJECT_MEMBER_GRANT]
    grantee: Grantee
    relation: Relation


class ProjectMemberRevoke(AuditRecord):
    """A principal's membership or administration of a project was taken back."""

    action: Literal[AuditAction.PROJECT_MEMBER_REVOKE]
    grantee: Grantee
    relation: Relation


class PrincipalDelete(AuditRecord):
    """A principal was removed from the estate."""

    action: Literal[AuditAction.PRINCIPAL_DELETE]
    revoked: Annotated[int, Field(description="How many grants it held.")]


class PrincipalSearch(AuditRecord):
    """Principals were searched by name, email or key. The text searched for is not recorded."""

    action: Literal[AuditAction.PRINCIPAL_SEARCH]
    search_length: Annotated[int, Field(description="How many characters were searched for.")]
    served: Annotated[int, Field(description="How many principals were answered.")]


class PrincipalNames(AuditRecord):
    """The names of principals were read."""

    action: Literal[AuditAction.PRINCIPAL_NAMES]
    asked: Annotated[int, Field(description="How many principals were asked about.")]
    named: Annotated[int, Field(description="How many were answered with a name.")]


class RoleCreate(AuditRecord):
    """A role was created in a project."""

    action: Literal[AuditAction.ROLE_CREATE]
    project: ProjectId
    name: Annotated[str, Field(description="The role's name.")]


class RoleUpdate(AuditRecord):
    """A role's description was changed. The text is not recorded."""

    action: Literal[AuditAction.ROLE_UPDATE]
    project: ProjectId
    name: Annotated[str, Field(description="The role's name.")]


class RoleDelete(AuditRecord):
    """A role was deleted, with every grant it held or was held by."""

    action: Literal[AuditAction.ROLE_DELETE]
    project: ProjectId
    removed: Annotated[int, Field(description="How many grants went with it.")]


class RoleAssign(AuditRecord):
    """A principal or another role was put in a role."""

    action: Literal[AuditAction.ROLE_ASSIGN]
    project: ProjectId
    grantee: Grantee


class RoleUnassign(AuditRecord):
    """A principal or another role was taken out of a role."""

    action: Literal[AuditAction.ROLE_UNASSIGN]
    project: ProjectId
    grantee: Grantee


class RoleOwnerAdd(AuditRecord):
    """A principal was made an owner of a role."""

    action: Literal[AuditAction.ROLE_OWNER_ADD]
    project: ProjectId
    grantee: Grantee


class RoleOwnerRemove(AuditRecord):
    """A principal's ownership of a role was taken back."""

    action: Literal[AuditAction.ROLE_OWNER_REMOVE]
    project: ProjectId
    grantee: Grantee


class ErasureObligationRecorded(AuditRecord):
    """An obligation to erase rows of a table was recorded."""

    action: Literal[AuditAction.ERASURE_OBLIGATION_RECORDED]
    obligation: Obligation
    deadline: Annotated[str, Field(description="When the erasure is due.", json_schema_extra={"format": "date-time"})]


class ErasureRefObliged(AuditRecord):
    """An erasure obligation covers one branch of the table."""

    action: Literal[AuditAction.ERASURE_REF_OBLIGED]
    obligation: Obligation
    ref: Annotated[str, Field(description="The branch, `main` for the table's own history.")]
    version: Annotated[int, Field(description="The branch's newest version when the obligation was recorded.")]


class ErasureHiddenBranchPurged(AuditRecord):
    """A deleted branch that could still be restored was ended for an erasure."""

    action: Literal[AuditAction.ERASURE_HIDDEN_BRANCH_PURGED]
    branch: Branch


class DeregisterHiddenBranchPurged(AuditRecord):
    """A deleted branch that could still be restored was ended with its table's registration."""

    action: Literal[AuditAction.DEREGISTER_HIDDEN_BRANCH_PURGED]
    branch: Branch


class ErasureObligationVerified(AuditRecord):
    """What an erasure obligation still leaves was checked."""

    action: Literal[AuditAction.ERASURE_OBLIGATION_VERIFIED]
    obligation: Obligation
    state: Annotated[str, Field(description="The obligation's state after the check.")]
    open_surfaces: Annotated[str, Field(description="Where the rows can still be read, comma-separated.")]


class ExpireVersions(AuditRecord):
    """Maintenance deleted old versions of a table, or files no version names."""

    action: Literal[AuditAction.EXPIRE_VERSIONS]
    dataset: Annotated[str, Field(description="The URI of the table's data.")]
    table: TableName | None = None
    old_versions_removed: Annotated[int, Field(description="How many versions went.")]
    bytes_removed: Annotated[int, Field(description="How many bytes went from the table's own location.")]
    base_files_removed: Annotated[int, Field(description="How many files went from the table's other data directories.")]
    base_bytes_removed: Annotated[int, Field(description="How many bytes went from them.")]
    duration_seconds: Annotated[float, Field(description="How long the maintenance pass took.")]


class CloneEndingFinish(AuditRecord):
    """What a removed clone still held on its source tables was released."""

    action: Literal[AuditAction.CLONE_ENDING_FINISH]
    reason: Reason | None = None
    table: TableName | None = None
    ending: Annotated[str, Field(description="The id of the ending.")] | None = None
    sources_released: Annotated[str, Field(description="The tables a tag was released on, comma-separated.")] | None = None
    kept: Annotated[bool, Field(description="Whether nothing was released, because the clone still stands.")] | None = None


class TrashRelease(AuditRecord):
    """A dropped object's grants were taken back at the end of its time in the trash."""

    action: Literal[AuditAction.TRASH_RELEASE]
    reason: Reason | None = None
    tuples_revoked: Annotated[int, Field(description="How many grants went.")] | None = None
    stamped: Annotated[bool, Field(description="Whether the object is marked released, so that its data may be deleted.")] | None = None


class TrashEnd(AuditRecord):
    """A dropped object was forgotten after its data was deleted."""

    action: Literal[AuditAction.TRASH_END]
    reason: Reason | None = None
    tuples_revoked: Annotated[int, Field(description="How many grants went.")] | None = None


class EventsOwedRetry(AuditRecord):
    """An event the bus had refused was queued to be sent again."""

    action: Literal[AuditAction.EVENTS_OWED_RETRY]
    topic: Annotated[str, Field(description="The topic it goes to.")]


class EventsOwedEnd(AuditRecord):
    """An event the bus had refused was given up."""

    action: Literal[AuditAction.EVENTS_OWED_END]
    topic: Annotated[str, Field(description="The topic it was for.")]


class IdempotentReplay(AuditRecord):
    """An earlier attempt's answer was given again under its idempotency key: nothing ran."""

    action: Literal[AuditAction.IDEMPOTENT_REPLAY]
    table: TableName | None = None
    namespace: NamespaceName | None = None


#: The model of each action's record.
RECORDS: Final[frozendict[str, type[AuditRecord]]] = frozendict(
    {get_args(model.model_fields["action"].annotation)[0]: model for model in AuditRecord.__subclasses__()}
)
# Refused at import, since `audit` would otherwise fail the door that records such an action.
if _unmodelled := sorted(set(AuditAction) - RECORDS.keys()):
    raise ValueError(f"audit actions with no record model: {', '.join(_unmodelled)}")


class _LeftOutNeverNull(GenerateJsonSchema):
    """The schema of a record as it is written, where a field with no value is absent rather than null."""

    @override
    def field_title_should_be_set(self, schema: object) -> bool:
        return False

    @override
    def nullable_schema(self, schema: core_schema.NullableSchema) -> JsonSchemaValue:
        return self.generate_inner(schema["schema"])

    @override
    def default_schema(self, schema: core_schema.WithDefaultSchema) -> JsonSchemaValue:
        return self.generate_inner(schema["schema"])


def audit_schema() -> dict[str, Any]:
    """The JSON Schema of the audit record: one definition per action, named by it."""
    refs, definitions = models_json_schema([(model, "validation") for model in RECORDS.values()], schema_generator=_LeftOutNeverNull)
    return {
        "$schema": GenerateJsonSchema.schema_dialect,
        "title": f"rask audit record, format {AUDIT_FORMAT}",
        "description": "One record of the `lance.audit` log scope, by its `audit.*` attributes. `audit.action` says which definition it follows.",
        "oneOf": [refs[(model, "validation")] for model in RECORDS.values()],
        **definitions,
    }


__all__ = ["AUDIT_FORMAT", "RECORDS", "AuditAction", "AuditFormat", "AuditOutcome", "AuditRecord", "audit_schema"]
