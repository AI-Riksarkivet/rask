"""The request and answer models of the catalog's own API.

A class name here is a schema name in the published OpenAPI document, and a class docstring its description. The Lance
Namespace operations use the models of the installed `lance_namespace` instead.
"""

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, WithJsonSchema, field_validator, model_validator

from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.owed_rows import EventTopic
from lakehouse.lancekit.features import TableFileFormat
from lakehouse.records.maintenance_due import CompactionDue, IndexDue, MaintenanceJob
from lakehouse.records.maintenance_outcomes import DeclinedBy, FailedStep, PassOutcomeRecord
from lakehouse.records.warehouse_records import DeleteMode, WarehouseRecord, WarehouseStatus


#: A timestamp answered exactly as its record stores it, so with `+00:00` where a plain `AwareDatetime` writes `Z`. It is an
#: assignment because a `type` statement would publish it as a named schema.
StoredInstant = Annotated[
    AwareDatetime,
    PlainSerializer(datetime.isoformat, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


class RequestBody(BaseModel):
    """A request body. A field it does not define is refused 400 (code 13), so a misspelled one is never ignored."""

    model_config = ConfigDict(extra="forbid")


# Access: reviews, checks, grants and the relationship graph


class RelationGrants(BaseModel):
    """One action and every user who may perform it; `*` stands for everyone."""

    relation: str
    users: list[str]
    #: True when there may be more users than the answer lists.
    truncated: bool = False
    #: True when whoever holds a grant on something inside the object may do it too, and is not listed.
    also_held_beneath: bool = False


class AccessListResponse(BaseModel):
    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    grants: list[RelationGrants]
    #: True when any entry of `grants` is truncated.
    truncated: bool = False


class ManagedAccessRequest(RequestBody):
    """Turn managed access on or off for one container."""

    enabled: bool


class ManagedAccessResponse(BaseModel):
    """The container and whether managed access is on, also when the request changed nothing."""

    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    managed_access: bool


class MyPermissionsResponse(BaseModel):
    """What the caller may do on one object: each action that exists on it, and whether the caller may perform it."""

    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    subject: str
    permissions: dict[str, bool]


#: The most (relation, object) questions one batch self-view asks: the most checks one request sends at once.
MOST_SELF_VIEW_QUESTIONS: Final = 1000

#: The kinds of object a caller may ask its own permissions on.
type SelfViewKind = Literal["table", "namespace", "warehouse", "project", "classification"]


class SelfViewItem(RequestBody):
    """One object the caller asks about, and the actions it asks about.

    `id` is the name of a table or namespace, and the id of a warehouse, project or classification label. `uuid` picks one
    table or namespace among those that hold or held the name, and is how a dropped one is asked about. Without
    `relations`, every action that exists on the kind is asked.
    """

    kind: SelfViewKind
    id: str
    uuid: str | None = None
    relations: list[str] | None = Field(default=None, min_length=1)


class MyPermissionsBatchRequest(RequestBody):
    """The objects the caller asks its own permissions on, at most 1,000 pairs of object and action.

    Whether the caller may see an object (`can_get_metadata`) counts as one more pair for it, unless the item asks that itself.
    """

    items: list[SelfViewItem] = Field(min_length=1, max_length=MOST_SELF_VIEW_QUESTIONS)


class ObjectPermissions(BaseModel):
    """Whether the caller may perform each action asked about one object, which is named as the request named it.

    Every action is `false` on an object the caller may not see, and equally on one that does not exist. `uuid` is null
    when the request gave none.
    """

    kind: SelfViewKind
    id: str
    uuid: str | None = None
    permissions: dict[str, bool]


class MyPermissionsBatchResponse(BaseModel):
    """One entry per item asked, in the order asked."""

    results: list[ObjectPermissions]


#: The kinds of object a grant listing names.
type GrantKind = Literal["project", "role", "warehouse", "namespace", "table"]


class TrashedObject(BaseModel):
    """The dropped table or namespace a grant is on. An undrop before `expires_at` brings the grant back with it."""

    #: Names the object to its undrop and to `access/revoke` (`?uuid=`), since another object may have taken its name.
    uuid: str
    expires_at: StoredInstant


class ScopedGrant(BaseModel):
    """One direct grant: `user` holds `relation` on `object`."""

    kind: GrantKind
    #: A table or namespace by its uuid (`table:<uuid>`), any other object by its id.
    object: str
    #: The object's current name, or the name it was dropped under when it is in the trash.
    name: str
    #: Set when the object is in the trash.
    trashed: TrashedObject | None = None
    #: Who holds the grant, in the form a revoke takes: `user:<key>`, percent-encoded, or a userset such as
    #: `role:<id>#assignee`.
    user: str
    relation: str
    #: When the grant was made. A time-limited grant given another end was made anew.
    since: AwareDatetime | None = None
    #: When a time-limited grant ends or ended; `None` for a permanent one.
    expires_at: AwareDatetime | None = None


class ScopedGrantPage(BaseModel):
    """A page of grants in object order. An object's grants are never split over two pages.

    `page_token` continues the listing and is null on the last page.
    """

    grants: list[ScopedGrant]
    page_token: str | None = None


class AccessCheckRequest(RequestBody):
    """The question whether `user` holds the action `relation` on this object.

    `user` is a principal (`<idp-id>~<subject>`), everyone (`user:*`), or a userset such as `role:<id>#assignee`. A userset is
    answered for one member who holds nothing else. One whose relation takes no user is refused 400.
    """

    user: str
    relation: str


class AccessCheckResponse(BaseModel):
    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    user: str
    relation: str
    allowed: bool


class AccessGrantRequest(RequestBody):
    """Grant or revoke one relation.

    `user` is a principal (`dex~alice`) or a userset (`role:<id>#assignee`). `relation` is one that can be granted on this kind of
    object, such as `reader` or `owner`; an action (`can_*`) and the `parent` relation cannot.
    """

    user: str
    relation: str


class AccessGrantResponse(BaseModel):
    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    user: str
    relation: str
    granted: bool  # true after a grant, false after a revoke
    #: False when the grant already stood, or when there was none to revoke.
    changed: bool


class TupleCondition(RequestBody):
    """The condition a grant holds under, and the values stored with the grant.

    A time-limited grant names `non_expired_grant` with `grant_time` and `grant_duration`. `current_time` is refused here: it is
    given with each check.
    """

    name: str
    context: dict[str, Any] = Field(default_factory=dict)


class AccessTuple(RequestBody):
    """One relationship as the authorization store holds it.

    `user` is a full subject: `user:<id>`, or a userset such as `role:<id>#assignee`.
    """

    user: str
    relation: str
    object: str
    condition: TupleCondition | None = None
    """The condition the grant holds under, such as a time limit; `None` for a permanent grant."""


class NamedAccessTuple(AccessTuple):
    """A relationship with the current name of its object.

    `name` is null for an object that is no table or namespace, and for one that no longer exists. `since` is when the store
    took the relationship, and is null for one it was not read from.
    """

    name: str | None = None
    since: AwareDatetime | None = None


class AccessTuplesPage(BaseModel):
    """One page of relationships. `continuation` requests the next page and is `null` on the last one."""

    tuples: list[NamedAccessTuple]
    continuation: str | None


class PrincipalRecord(BaseModel):
    """A principal an estate admin removed: who it was, who removed it and when."""

    principal: str
    #: `service` for a service account of the cluster, else `person`.
    kind: Literal["person", "service"]
    deleted_at: AwareDatetime
    #: The estate admin who removed it.
    deleted_by: str


class PrincipalDeleted(BaseModel):
    """The removed principal, and how many of its grants this request revoked."""

    record: PrincipalRecord
    revoked: int


class AccessModelResponse(BaseModel):
    """The authorization model in OpenFGA's language, and the id of the version every check uses."""

    dsl: str
    authorization_model_id: str
    conditions: dict[str, dict[str, str]] = Field(default_factory=dict)
    """Each condition's parameters with their types: `{"non_expired_grant": {"grant_time": "timestamp", ...}}`."""


class CheckContext(BaseModel):
    """The values a check gives the model's conditions. One that no condition declares changes nothing."""

    model_config = ConfigDict(extra="allow")

    #: Read here because OpenFGA reads it only where a condition applies, and its refusal is answered as an outage.
    current_time: AwareDatetime | None = None


class AccessCheckBody(AccessTuple):
    """The question whether `user` holds `relation` on `object`, with the values its conditions need.

    `context` may give `current_time` to ask about another moment; without it the check uses the time now. A userset
    (`role:<id>#assignee`) is answered for one member who holds nothing else. One whose relation takes no user is refused 400.
    """

    context: CheckContext = Field(default_factory=CheckContext)


class AccessCheckResult(BaseModel):
    """Whether the access holds. `checked` is the relationship that was asked about, with `user` in its full form."""

    allowed: bool
    checked: NamedAccessTuple


class AccessListObjectsRequest(RequestBody):
    """The question which objects of `type` a subject holds `relation` on.

    `user` is a principal (`<idp-id>~<subject>`), a full subject or a userset. A userset is answered for one member who holds
    nothing else. One whose relation takes no user is refused 400.
    """

    user: str
    relation: str
    type: str


class AccessListObjectsResponse(BaseModel):
    """The objects the subject reaches, and the question as it was asked, with `user` in its full form."""

    objects: list[str]
    user: str
    relation: str
    type: str
    #: True when there may be more objects than the answer lists.
    truncated: bool = False
    #: The current name of each table and namespace in `objects`; one that no longer exists is left out.
    names: dict[str, str] = Field(default_factory=dict)


class AccessListUsersRequest(RequestBody):
    """The question who holds `relation` on `object`.

    One request lists one kind of subject. The default is users; `user_type: role` with `user_relation: assignee` lists roles
    instead. A role is listed only where a member who holds nothing else has the access. A `user_relation` that takes no
    user is refused 400.
    """

    object: str
    relation: str
    user_type: str = "user"
    user_relation: str | None = None


class AccessListUsersResponse(BaseModel):
    """Everyone who holds the relation, directly, through a role or through a parent object; `*` stands for everyone.

    `truncated` is true when there may be more than the answer lists. `also_held_beneath` is true when whoever holds a
    grant on something inside the object holds the relation too, and is not listed.
    """

    users: list[str]
    object: str
    #: The current name of `object` when it is a table or a namespace.
    name: str | None = None
    relation: str
    user_type: str
    user_relation: str | None = None
    truncated: bool
    also_held_beneath: bool


class AccessExpandTupleToUserset(BaseModel):
    """A step to related objects.

    `tupleset` is the relation followed, such as `namespace:<uuid>#parent`, and `computed` the relations that count on the
    objects it leads to.
    """

    tupleset: str | None = None
    computed: list[str] = Field(default_factory=list)


class AccessExpandLeaf(BaseModel):
    """An end of the tree, with one of three fields set.

    `users` lists subjects, `computed` names another relation of the same object, and `tuple_to_userset` a step to related
    objects.
    """

    users: list[str] | None = None
    computed: str | None = None
    tuple_to_userset: AccessExpandTupleToUserset | None = None
    expanded: list[AccessExpandNode] | None = None
    """What the leaf leads to; `None` when it was not followed."""
    continues: bool | None = None
    """True when the leaf leads further than the requested depth."""


class AccessExpandNode(BaseModel):
    """One node of the tree, which combines its children by `union`, `intersection` or `difference`, or is a `leaf`."""

    name: str | None = None
    leaf: AccessExpandLeaf | None = None
    union: list[AccessExpandNode] | None = None
    intersection: list[AccessExpandNode] | None = None
    difference: AccessExpandDifference | None = None
    truncated: bool | None = None
    """True when the node was nested too deep to answer whole."""
    cycle: bool | None = None
    """True when the node leads back to itself, as when two namespaces are each other's parent."""


class AccessExpandDifference(BaseModel):
    """Those in `base` who are not in `subtract`."""

    base: AccessExpandNode | None = None
    subtract: AccessExpandNode | None = None


class AccessSimulateRequest(RequestBody):
    """The question whether `user` would hold `relation` on `object` if the `hypothetical` relationships existed.

    Nothing is written. A userset is answered for one member who holds nothing else.
    """

    user: str
    relation: str
    object: str
    hypothetical: list[AccessTuple] = Field(
        default_factory=list,
        max_length=10,
        description="The relationships to suppose, at most 10.",
    )


class AccessSimulateResult(BaseModel):
    """Whether the access would hold with the supposed relationships (`allowed`), and whether it holds without them (`baseline`)."""

    allowed: bool
    baseline: bool
    checked: NamedAccessTuple
    hypothetical: list[AccessTuple]


class AccessExpandRequest(RequestBody):
    """The question how `relation` on `object` is made up.

    `depth` counts levels: 1 answers the relation alone, and more follow the other relations and parent objects it leads to.
    """

    object: str
    relation: str
    depth: int = Field(default=1, ge=1, le=6)


class AccessExpandResponse(BaseModel):
    """How `relation` on `object` is made up, which does not say whether anyone holds it.

    `tree` is null when nothing leads to the relation. An authorization store that cannot be read is a 503 instead.
    """

    tree: AccessExpandNode | None = None
    object: str
    #: The current name of `object` when it is a table or a namespace.
    name: str | None = None
    relation: str
    depth: int
    """The levels asked for."""


class GraphNode(BaseModel):
    """An object or subject in the graph. `label` is its id without the leading type."""

    id: str
    type: str
    label: str


class GraphEdge(BaseModel):
    """A grant, where `source` holds `relation` on `target`, or a `parent` edge from an object to its container."""

    source: str
    target: str
    relation: str
    #: When the grant or the edge was made.
    since: AwareDatetime | None = None
    #: When a time-limited grant ends or ended; `None` for a permanent one and for a `parent` edge.
    expires_at: AwareDatetime | None = None


class AccessGraphResponse(BaseModel):
    object: str
    #: The current name of a table or namespace, which `object` names by uuid; `None` for any other object.
    name: str | None = None
    nodes: list[GraphNode]
    edges: list[GraphEdge]


# Maintenance: old versions, due work and erasure


class GcRequest(RequestBody):
    """Which old versions to remove. At least one bound is required.

    With both, a version is removed only when it is older than `retention_days` and not among the latest `retain_versions`. A
    version is always kept until the storage credentials handed out while it was current have expired.
    """

    retention_days: int | None = Field(default=None, ge=1, le=3650)
    retain_versions: int | None = Field(default=None, ge=1, le=10000)

    @model_validator(mode="after")
    def _one_bound(self) -> Self:
        if self.retention_days is None and self.retain_versions is None:
            raise ValueError("provide retention_days and/or retain_versions")
        return self


class GcPreview(BaseModel):
    current_version: int
    total_versions: int
    eligible_versions: list[int]
    protected_tags: dict[str, int]
    retention_days: int | None
    retain_versions: int | None


class GcRunResult(BaseModel):
    ok: bool
    old_versions_removed: int
    bytes_removed: int


class DueTable(BaseModel):
    """A table that is due a compaction or an index optimization, as its last maintenance pass measured it."""

    #: The table's current name, or its last known one when the table is gone.
    table: str
    uuid: str
    version: int
    #: What a compaction would rewrite; `None` when none is due.
    compaction: CompactionDue | None = None
    indices: list[IndexDue] = Field(default_factory=list)
    #: The Lance maintenance jobs that clear what is due, in the order to run them (`docs/MAINTENANCE-JOBS.md`).
    jobs: list[MaintenanceJob] = Field(default_factory=list)
    #: The object whose maintenance policy applied; `None` when none did.
    policy: str | None = None
    evaluated_at: AwareDatetime


class MaintenanceDueResponse(BaseModel):
    """A page of tables with maintenance due, in table order. `page_token` continues the listing."""

    tables: list[DueTable]
    page_token: str | None = None


class ErasureRequest(RequestBody):
    """Which rows to erase, and how much version history to keep."""

    #: The rows to remove, as a Lance filter expression.
    predicate: str
    #: The days of version history to keep. The default keeps none, since an older version would still show the erased rows.
    retain_days: Annotated[int, Field(ge=0, le=36500)] = 0
    #: The id of a recorded erasure on the table this one was derived from. That erasure stays open until every table
    #: derived from its table has one that follows it, directly or through others.
    follows: str | None = None


class ErasureVerifyRequest(RequestBody):
    """The predicate the erasure was requested with, given again because the catalog stores only its digest."""

    predicate: str


# Maintenance policies


class PolicyRequest(RequestBody):
    """The maintenance policy of one table, namespace or project. At least one field must be given.

    One policy governs a table: its own, or else the nearest namespace's, or else its project's. That policy supplies every
    setting, and a setting it leaves out takes the estate's default, never the value of a policy further up.

    - `retention_days` and `retain_versions` bound which old versions are removed. A tagged version is kept, and so is one
      whose storage credentials have not expired.
    - `cleanup_enabled: false` keeps every version.
    - `compact_enabled: false` and `optimize_indices_enabled: false` stop a compaction or an index optimization from being
      reported as due.
    - `compact_interval_hours` is the least time between two maintenance passes of a table.
    - `target_rows_per_fragment` is the fragment size a compaction aims at; without it Lance decides. Smaller fragments suit
      a table with many concurrent updates, larger ones a table that is mostly scanned.
    """

    retention_days: int | None = Field(default=None, ge=1, le=3650)
    retain_versions: int | None = Field(default=None, ge=1, le=100_000)
    compact_enabled: bool = True
    compact_interval_hours: int | None = Field(default=None, ge=1, le=8760)
    target_rows_per_fragment: int | None = Field(default=None, ge=1024, le=10_000_000)
    cleanup_enabled: bool = True
    optimize_indices_enabled: bool = True
    # There is no field for Lance's own cleanup at commit (`lance.auto_cleanup.*`): it runs in whichever writer commits and
    # ignores a legal hold, so maintenance turns those keys off.

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        # Judged on what was sent, since a field sent at its default still means something: `compact_enabled: true` on a table
        # overrides a namespace's policy that turns it off.
        if not self.model_fields_set:
            raise ValueError("an empty policy changes nothing — set a field or delete the policy")
        return self


#: The kinds of object a maintenance policy is set on.
type PolicyKind = Literal["table", "namespace", "project"]


class EffectivePolicy(BaseModel):
    """The settings maintenance applies to a table now, with the estate's default for each one its policy leaves out."""

    #: The object whose policy governs the table; absent when none does.
    kind: PolicyKind | None = None
    id: str | None = None
    #: The days a version is kept; absent when the policy bounds versions by `retain_versions` alone.
    retention_days: int | None = None
    retain_versions: int | None = None
    cleanup_enabled: bool = True
    compact_enabled: bool = True
    optimize_indices_enabled: bool = True
    #: The least hours between two passes; absent when every pass maintains the table.
    compact_interval_hours: int | None = None
    #: Absent when Lance decides the size of a fragment.
    target_rows_per_fragment: int | None = None


class PolicyResponse(BaseModel):
    # A field of `PolicyRequest` that is missing here would be dropped from every answer without an error.
    kind: PolicyKind
    #: The name of the table or namespace, or the project's id.
    id: str
    #: The uuid of the table or namespace; `None` for a project.
    uuid: str | None = None
    #: The buckets of the project's active warehouses when the policy was set. The policy governs every warehouse of the
    #: project, later ones included. Absent where the project had none, and for a table or namespace.
    buckets: list[str] | None = None
    retention_days: int | None = None
    retain_versions: int | None = None
    compact_enabled: bool = True
    compact_interval_hours: int | None = None
    target_rows_per_fragment: int | None = None
    cleanup_enabled: bool = True
    optimize_indices_enabled: bool = True
    #: Tells this answer from `PolicyUnset`. It has no default, so the schema marks it required and a typed client can
    #: narrow on it.
    set: Literal[True]
    #: What governs the table now, answered only when one table's policy is described.
    effective: EffectivePolicy | None = None


class PolicyUnset(BaseModel):
    """The answer for an object that exists and has no maintenance policy of its own."""

    kind: PolicyKind
    #: The name of the table or namespace, or the project's id.
    id: str
    #: The uuid of the table or namespace; `None` for a project.
    uuid: str | None = None
    set: Literal[False]
    #: What governs the table now, answered only for a table.
    effective: EffectivePolicy | None = None


class PolicyDeleteResponse(BaseModel):
    status: Literal["deleted"]
    kind: PolicyKind
    id: str


class ProjectPoliciesResponse(BaseModel):
    """Every maintenance policy set on the project and on the namespaces and tables in its warehouses.

    `warehouses` and `buckets` are the project's. The policies are listed as they were set. To see which one governs a table,
    describe that table's policy.
    """

    project: str
    buckets: list[str]
    warehouses: list[str]
    policies: list[PolicyResponse]


# Warehouses


class DeleteProfile(RequestBody):
    """What a drop in the warehouse does.

    `hard` destroys the table at once. `soft` keeps it recoverable for `grace_days`, after which its grants are revoked and
    its data waits to be purged. `estate` removes the warehouse's own profile, so the estate's default applies.
    """

    mode: DeleteMode
    #: The days a drop stays recoverable, fractions allowed. Required for `soft` and refused for the others.
    grace_days: float | None = Field(default=None, gt=0, le=365)

    @model_validator(mode="after")
    def _grace_matches_mode(self) -> Self:
        if (self.mode is DeleteMode.SOFT) != (self.grace_days is not None):
            raise ValueError("a `soft` delete profile needs `grace_days`, and `hard` and `estate` take none")
        return self

    @classmethod
    def own(cls, record: WarehouseRecord) -> Self | None:
        """The profile the warehouse sets itself, `None` where the estate's default applies."""
        mode = record.delete_mode
        return None if mode in (None, DeleteMode.ESTATE) else cls(mode=mode, grace_days=record.trash_grace_days)

    @classmethod
    def keeping(cls, grace_days: float) -> Self:
        """The profile that keeps a drop for `grace_days`: `hard` for 0."""
        return cls(mode=DeleteMode.SOFT, grace_days=grace_days) if grace_days else cls(mode=DeleteMode.HARD)


class CreateWarehouseRequest(RequestBody):
    id: str
    project: str
    bucket: str | None = None  # the warehouse's id when absent
    #: Whether a delete of the warehouse is refused. Absent leaves an existing warehouse as it is and a new one unprotected.
    protected: bool | None = None
    #: The object store of the warehouse's bucket. Absent uses the estate's store, and an empty string returns an existing
    #: warehouse to it. Any other store is refused 400, since the catalog would sign requests to it with the estate's own
    #: credential. Never put a credential here.
    endpoint: str | None = None
    #: What a drop in the warehouse does. Absent leaves an existing warehouse as it is and gives a new one the estate's
    #: default; `{"mode": "estate"}` returns to that default.
    delete_profile: DeleteProfile | None = None
    #: `git` puts the warehouse under git's control: only the identity that applies the git declaration may send it, and from
    #: then on only that identity may change the warehouse. The create then grants its caller nothing. A warehouse that
    #: exists and is not git's is refused 409, unless `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a warehouse that exists and is not git's, and give it the settings named here. Only with `managed_by: git`.
    adopt: bool = False
    #: Take over a bucket that exists and is marked for no warehouse. It may hold anyone's data, so this needs
    #: `can_adopt_bucket` on the estate. A bucket marked for another warehouse is refused all the same.
    adopt_bucket: bool = False

    @model_validator(mode="after")
    def _only_a_declared_create_adopts(self) -> Self:
        if self.managed_by is None and self.adopt:
            raise ValueError("`adopt` takes a warehouse over for git, so it is sent only with `managed_by: git`")
        return self


class WarehouseResponse(BaseModel):
    id: str
    bucket: str
    root_uri: str
    project: str
    status: WarehouseStatus
    #: True while a delete is refused without `force=true`; absent otherwise.
    protected: bool | None = None
    #: Who protected it: a user, `system:declaration`, or `anonymous` when no caller was verified. `None` while it is
    #: unprotected.
    protected_by: str | None = None
    #: The object store the warehouse was created with; absent for the estate's.
    endpoint: str | None = None
    created_at: StoredInstant
    #: `git` while git controls the warehouse: a change of its status, protection or delete profile, and its delete, are then
    #: refused to everyone but the identity that applies the git declaration.
    managed_by: Literal["git", "self"] = "self"
    #: The warehouse's own delete profile; `None` when the estate's default applies.
    delete_profile: DeleteProfile | None = None
    #: What a drop in the warehouse does now, `soft` or `hard`: its own profile, or the estate's default where it has none.
    effective_delete_profile: DeleteProfile

    @classmethod
    def of(cls, record: WarehouseRecord, *, estate: float) -> Self:
        """The answer for `record`. `estate` is the days the estate keeps a drop where the warehouse sets nothing."""
        return cls(
            id=record.id,
            bucket=record.bucket,
            root_uri=record.root_uri,
            project=record.project,
            status=record.status,
            protected=True if record.protected else None,
            protected_by=record.protected_by,
            endpoint=record.endpoint,
            created_at=record.created_at,
            managed_by="git" if record.managed_by == "git" else "self",
            delete_profile=DeleteProfile.own(record),
            effective_delete_profile=DeleteProfile.keeping(record.grace_days(estate=estate)),
        )


class WarehouseListing(BaseModel):
    """A page of the warehouses the caller may see. `page_token` continues the listing and is absent on the last page."""

    warehouses: list[WarehouseResponse]
    page_token: str | None = None


class VendedCredentials(BaseModel):
    """Storage credentials for one table, for reading or for writing.

    `storage_options` can be passed to Lance as it is. Ask for new credentials before `expires_at_millis`; without it
    they do not expire.
    """

    storage_options: dict[str, str]
    expires_at_millis: int | None = None


#: Whether credentials were issued (`direct`) or the client goes through the catalog's data endpoints (`server_mediated`).
type VendMode = Literal["direct", "server_mediated"]


class CredentialResponse(BaseModel):
    """How to reach a table's data.

    With `mode: direct`, `credentials` give access to the object store: write under `location`, and commit through
    `CreateTableVersion` as the version after `read_version`. With `mode: server_mediated` there are no credentials, and the
    client uses the catalog's data endpoints.
    """

    mode: VendMode
    credentials: VendedCredentials | None = None
    location: str | None = None
    read_version: int | None = None
    #: The file version and stable row id setting every file written must have, or the commit is refused. For a table with no
    #: version yet it is what the first commit must have. `None` when the credentials are for reclaiming a dropped table.
    file_format: TableFileFormat | None = None


# Events the message bus refused


class RefusedEventSummary(BaseModel):
    """An event the message bus refused, which is not sent again unless it is retried."""

    #: Names the event to a retry.
    event_id: str
    #: The stream the event belongs to: `control` or `lineage`.
    topic: EventTopic
    #: The event's own type and subject, when it could be read.
    type: str | None = None
    subject: str | None = None
    #: Why it was refused, beginning with `invalid`, `signature` or `oversize`.
    refusal: str
    owed_at: datetime
    refused_at: datetime


class RefusedEventsPage(BaseModel):
    """A page of refused events, oldest first."""

    events: list[RefusedEventSummary]
    #: The `after` of the next page; `None` on the last one.
    next: int | None = None


class RetriedEvent(BaseModel):
    """A refused event that will be sent again shortly."""

    event_id: str
    state: Literal["owed"] = "owed"


class EndedEvent(BaseModel):
    """A refused event that was deleted and will never be sent."""

    event_id: str
    state: Literal["ended"] = "ended"


# Deletion protection, labels, data contracts and the trash


class SetProtectionRequest(RequestBody):
    """Whether a delete is refused. Sending the same value again changes nothing."""

    protected: bool


class ProtectionResponse(BaseModel):
    id: str
    protected: bool
    #: Who protected it, `anonymous` when no caller was verified. `None` while it is unprotected, and in the answer to a
    #: change.
    set_by: str | None = None


type LabelKind = Literal["marker", "free_text", "enumerated"]
type LabelScope = Literal["namespace", "table"]


class LabelDefinition(BaseModel):
    """One label a project defines."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Given at the first definition and kept while the name is defined.
    uuid: str
    project: str
    name: str
    description: str | None = None
    #: The kinds of object the label may be attached to.
    scope: list[LabelScope] = Field(min_length=1)
    kind: LabelKind
    #: The values an `enumerated` label may hold; `None` for the other kinds.
    allowed_values: list[str] | None = None
    defined_by: str | None = None
    defined_at: StoredInstant


class LabelDefinitionRequest(RequestBody):
    """A label to define, or a change to one that is defined.

    A label's scope and allowed values can only grow and its kind cannot change, so every label already attached stays
    valid.
    """

    name: str
    #: The name the label has now, to rename it to `name`. The objects that carry it keep it under the new name.
    renamed_from: str | None = None
    description: str | None = Field(default=None, max_length=1024)
    #: The kinds of object it may be attached to.
    scope: list[LabelScope]
    #: `marker` carries no value, `free_text` any value, and `enumerated` one of `allowed_values`.
    kind: LabelKind
    # Bounded because a description of an object's labels carries its project's definitions whole.
    allowed_values: list[str] | None = Field(default=None, max_length=1000)


class SetLabelRequest(RequestBody):
    """A label to attach, which the object's project must define, and its value; a marker carries none."""

    name: str
    value: str | None = None


class RemoveLabelRequest(RequestBody):
    """A label to remove from the object."""

    name: str


class LabelAttachment(BaseModel):
    """Who gave an object a label with the value it carries, and when."""

    #: The OpenFGA user that set it (`user:<principal>`), `anonymous` when no caller was verified.
    set_by: str | None = None
    set_at: AwareDatetime


class ObjectLabelsResponse(BaseModel):
    """The labels a table or namespace carries, each with its value (null for a marker)."""

    kind: LabelScope
    id: str
    uuid: str
    labels: dict[str, str | None]
    #: Who set each of `labels` and when, by the label's name.
    attachments: dict[str, LabelAttachment]
    #: The labels that may be attached to this kind of object, answered when one object is described.
    available: list[LabelDefinition] | None = None


class ContractResponse(BaseModel):
    """The data contract of a table."""

    table: str
    uuid: str
    #: The ODCS v3 document as it was set; `None` when the table has no contract.
    contract: dict[str, Any] | None = None
    set_by: str | None = None
    set_at: AwareDatetime | None = None


class LabelledObjectsResponse(BaseModel):
    """A page of the project's labelled objects the caller may see, each under its current name."""

    project: str
    objects: list[ObjectLabelsResponse]
    page_token: str | None = None


class TrashEntry(BaseModel):
    """A dropped table or namespace that is in the trash."""

    kind: Literal["table", "namespace"]
    #: The name it had when it was dropped, which an undrop restores.
    id: str
    #: Names the object to an undrop (`?uuid=`), since several dropped objects may have had the same name.
    uuid: str
    location: str
    dropped_by: str
    dropped_at: StoredInstant
    #: When recovery ends: after it an undrop is refused, the object's grants are revoked and its data waits to be purged.
    expires_at: StoredInstant
    #: True once `expires_at` has passed. The data may still be stored then.
    expired: bool = False


#: A fixed sentence per step that failed. The failure's own message is never answered, since it may name a location or
#: repeat what the store said.
_PASS_SUMMARIES: Final[dict[FailedStep | None, str]] = {
    None: "the last maintenance pass completed",
    "open": "maintenance could not open the table",
    "refs": "maintenance could not read the table's tags and branches",
    "maintain": "maintenance failed reclaiming the table's old versions",
    "auto_cleanup": "maintenance could not disarm commit-path cleanup on the table",
    "committed files": "maintenance could not check the files the table's commits added",
    "pass": "the maintenance pass failed before it had passed every dataset of the table",
}

#: A fixed sentence per reason a pass left the table, or a branch of it, alone.
_DECLINED_SUMMARIES: Final[dict[DeclinedBy, str]] = {
    "manifest_flags": "maintenance declined the table: its manifest carries feature flags maintenance does not support",
    "invalid_ref": "maintenance declined a branch of the table: Lance cannot name the branch its directory spells",
    "nested_branch": "maintenance declined a branch of the table: other branches lie inside its directory",
    "governed_elsewhere": "maintenance declined the table: the catalog vended its credential at another location",
    "unauthenticated": "maintenance declined the table: the catalog did not accept maintenance's identity, or maintenance could not present it",
    "vending_not_direct": "maintenance declined the table: this deployment vends no direct credential",
    "unnamed": "maintenance declined the table: no catalog row names its dataset",
    "unidentified": "maintenance declined the table: its uuid, or that of a namespace above it, cannot be read",
    "vend_denied": "maintenance declined the table: the catalog refused maintenance a credential for it",
    "table_not_governed": "maintenance declined the table: the catalog knows no such table",
    "policy_interval": "maintenance skipped the table: its policy's interval has not elapsed since the last pass",
    "history_fenced": "maintenance skipped the table: a write of its tags or branches held its history",
    "policy_changed": "maintenance skipped the table: its policy changed while the pass ran",
}


class MaintenanceRemoval(BaseModel):
    """What one maintenance pass removed from a table and its branches."""

    at: AwareDatetime
    #: How many old versions. It is 0 when the pass only deleted files that no version used.
    versions: int = Field(ge=0)
    #: How many bytes that freed.
    bytes: int = Field(ge=0)


class LastMaintenancePass(BaseModel):
    """The table's last maintenance pass: when it ran and how it ended.

    `declined` means the pass left the table, or a branch of it, alone. The cause of a failure is only in the maintenance log,
    for the operator.
    """

    attempted_at: AwareDatetime
    outcome: Literal["ok", "failed", "declined"]
    #: The step that failed; absent when none did.
    failed_at: FailedStep | None = None
    #: The kind of error (`OSError`, `ValueError`); absent when none happened.
    error_class: str | None = None
    #: Why the pass left the table, or a branch of it, alone; absent when it did not.
    declined_by: DeclinedBy | None = None
    summary: str
    #: How many passes in a row have failed, this one included.
    consecutive_failures: int = Field(ge=0)
    #: The last pass that removed anything, which may be an earlier one; absent when none has. What the table's own
    #: `maintenance/run` door removes is not counted here.
    last_removal: MaintenanceRemoval | None = None

    @classmethod
    def of(cls, record: PassOutcomeRecord) -> Self:
        """The answer for `record`."""
        # A failed pass may leave the reason of an earlier one in the row.
        declined_by = record.declined_by if record.ok else None
        outcome = "failed" if not record.ok else "ok" if declined_by is None else "declined"
        return cls(
            attempted_at=record.attempted_at,
            outcome=outcome,
            failed_at=record.failed_at,
            error_class=record.error_class,
            declined_by=declined_by,
            summary=_PASS_SUMMARIES[record.failed_at] if declined_by is None else _DECLINED_SUMMARIES[declined_by],
            consecutive_failures=record.consecutive_failures,
            last_removal=None if record.last_removal is None else MaintenanceRemoval.model_validate(record.last_removal, from_attributes=True),
        )


class TableTasks(BaseModel):
    """What is pending for a table's name, and what last ran.

    `trash` lists the dropped tables of this name the caller may see. `maintenance` is about the table that has the name now,
    and is absent when no pass ran or the caller may not describe the table.
    """

    trash: list[TrashEntry]
    maintenance: LastMaintenancePass | None = None


class TrashListing(BaseModel):
    """A page of the warehouse's dropped tables and namespaces the caller may describe."""

    objects: list[TrashEntry]
    #: Continues the listing; absent on the last page.
    page_token: str | None = None


# The caller, members, roles and declared grants


class MeProject(BaseModel):
    """A project the caller belongs to, with its strongest role there."""

    project: str
    role: Literal["admin", "member"]


#: The lookups behind `/management/v1/me`.
type MeLookup = Literal["estate_admin", "can_create_project", "admin_projects", "member_projects"]


class MeResponse(BaseModel):
    """Who the caller is, what it may do across the estate, and the catalog that answers it."""

    sub: str
    name: str | None
    email: str | None
    estate_admin: bool
    #: Whether the caller may create a project.
    can_create_project: bool
    projects: list[MeProject]
    #: The version the answering catalog was built as; null where its build named none.
    catalog_version: str | None
    #: Whether every write is refused with 503 now, for the time of a migration.
    read_only: bool
    #: The lookups that got no answer in time. Each reads as `false`, or as no project, so check here before telling a user
    #: that it has none.
    unanswered: list[MeLookup] = Field(default_factory=list)


#: The roles that can be granted on a project.
type Rung = Literal["admin", "member"]
#: Every `Rung`, the most privileged first.
GRANTABLE: tuple[Rung, ...] = ("admin", "member")


class Member(BaseModel):
    """One direct grant on the project."""

    #: Who holds it, in the form a revoke takes: `user:<key>` or `role:<id>#assignee`.
    user: str
    relation: Rung
    #: `git` when the identity that applies the git declaration made the grant and may take it back; `self` when it was made
    #: through this API, which that identity leaves alone. It has no default, so a grant cannot go unmarked.
    managed_by: Literal["git", "self"]
    #: When the grant was made.
    since: AwareDatetime | None = None


class MemberList(BaseModel):
    members: list[Member]
    #: The roles that can be granted.
    grantable: list[Rung] = Field(default_factory=lambda: list(GRANTABLE))


class DeclaredGrant(BaseModel):
    """A grant the identity that applies the git declaration asked for on an object and has not withdrawn."""

    #: A principal (`dex~carol`) or a userset (`role:<id>#assignee`), in the form a grant or revoke takes.
    grantee: str
    relation: str
    #: False when the grant is gone although it was not withdrawn, or is held only for a limited time.
    held: bool
    #: False when the grant already stood when it was asked for; withdrawing it then leaves it in place.
    written: bool
    #: When the grant was made, which is before it was asked for where `written` is false. `None` while it is not held.
    since: AwareDatetime | None = None


class DeclaredGrantList(BaseModel):
    """The declared grants on one object, ordered by grantee and relation."""

    grants: list[DeclaredGrant]


class GrantRequest(RequestBody):
    #: A principal (`dex~gina`), or a full subject such as `user:<key>` or `role:<id>#assignee`.
    user: str = Field(min_length=1, max_length=256)
    relation: Rung


class RoleCreateRequest(RequestBody):
    """A role to create in a project. Its name is unique there."""

    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    #: `git` puts the role under git's control: only the identity that applies the git declaration may send it, and from then
    #: on only that identity may change who is in the role or delete it. A role of that name that exists and is not git's is
    #: refused 409, unless `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a role that exists and is not git's, with whoever is in it. Only with `managed_by: git`.
    adopt: bool = False

    @model_validator(mode="after")
    def _only_a_declared_create_adopts(self) -> Self:
        if self.managed_by is None and self.adopt:
            raise ValueError("`adopt` takes a role over for git, so it is sent only with `managed_by: git`")
        return self


class RoleRecord(BaseModel):
    """A project's role. In a grant it is written `role:<id>`."""

    id: UUID
    project: str
    name: str
    description: str | None = None
    created_at: AwareDatetime
    #: The principal that created it.
    created_by: str
    #: `git` while git controls the role, else `self`.
    managed_by: Literal["git", "self"] = "self"

    @field_validator("managed_by", mode="before")
    @classmethod
    def _an_unmarked_row_is_its_doors(cls, value: object) -> object:
        return "self" if value is None else value


class RoleHolder(BaseModel):
    """Someone in a role, or who owns it, and since when."""

    #: `user:<principal>`, or `role:<id>#assignee` for a role in the role: the form a removal takes.
    user: str
    since: AwareDatetime


class Role(RoleRecord):
    """A role, who is in it directly and who owns it, each ordered by `user`. A listing leaves both out."""

    #: The people and roles directly in it.
    assignees: list[RoleHolder] | None = None
    #: The people who may fill and empty the role besides the project's security admins. An owner is not in the role for
    #: owning it.
    owners: list[RoleHolder] | None = None


class RoleList(BaseModel):
    roles: list[Role]


class AssigneeRequest(RequestBody):
    """Who to add to a role or remove from it.

    `user` is a principal (`dex~gina`), its `user:` id, or another role of the same project (`role:<id>#assignee`).
    """

    user: str = Field(min_length=1, max_length=256)


class RoleOwnerRequest(RequestBody):
    """The person to make an owner of a role, or to take it from: a principal (`dex~gina`) or its `user:` id."""

    user: str = Field(min_length=1, max_length=256)


class RoleDescriptionRequest(RequestBody):
    """The description a role is given; null leaves it without one."""

    description: str | None = Field(max_length=1024)


class RoleDeleted(BaseModel):
    """The deleted role, and how many grants to it and on it were revoked."""

    role: RoleRecord
    tuples_revoked: int


# Event feeds


class EventsResponse(BaseModel):
    """The control events after the caller's cursor.

    Send `cursor` with the next request. `reset` is true when events after the caller's cursor are no longer kept, so the
    caller has missed some and must read again whatever it follows.
    """

    events: list[CatalogControlEvent]
    cursor: int
    reset: bool


class CommitEvent(BaseModel):
    """One announced commit.

    `seq` is its place in the feed. `event` is the CloudEvents envelope as it was published, with the signed OpenLineage event
    in `data`.
    """

    seq: int
    event: dict[str, Any]


class CommitEvents(BaseModel):
    """The commits after the caller's cursor that the caller may see.

    Send `cursor` with the next request. It also moves past commits the caller may not see, so a page may be empty and still
    move it. `reset` is true when commits after the caller's cursor are no longer kept, so the caller has missed some.
    """

    events: list[CommitEvent]
    cursor: int
    reset: bool


# Warehouse deletes, projects and the change feed


class DeleteWarehouseResponse(BaseModel):
    """What the delete removed, step by step."""

    id: str
    #: The warehouse's bucket, named also when it was not purged.
    bucket: str
    #: The namespaces a `cascade` dropped, nested ones included, in the order it dropped them. One that the bucket
    #: no longer lists is named only when it held a table: the names of the others went with the bucket.
    namespaces_dropped: list[str]
    #: The tables a `cascade` removed, by name, in the order it removed them. A table that was already in the trash is not
    #: listed.
    tables_removed: list[str]
    #: The grants removed on the warehouse and on every namespace and table removed with it.
    tuples_revoked: int
    #: True when the object store said that the bucket does not exist, so the delete removed only what the catalog records.
    bucket_missing: bool
    #: Whether the delete was asked to purge the bucket. False while the bucket's data is still stored.
    bucket_purged: bool
    objects_purged: int


class ProjectWarehouse(BaseModel):
    """One warehouse of a project."""

    id: str
    bucket: str
    status: WarehouseStatus


class ProjectResponse(BaseModel):
    """A project, and its warehouses and admins as far as the caller may see them."""

    project: str
    #: The warehouses the caller may see: all of them for whoever reads the project whole.
    warehouses: list[ProjectWarehouse]
    #: Everyone who may administer the project. `None` for a caller who only sees something in it, and when they could not
    #: be read.
    admins: list[str] | None
    #: True when the admins could not be read. It is false for a caller who is not shown them.
    admins_unanswered: bool = False
    #: Whether a delete of the project is refused without `force=true`.
    protected: bool = False
    #: Who protected it: a user, `system:declaration`, or `anonymous` when no caller was verified. `None` while it is
    #: unprotected, and for a caller who is not shown the admins.
    protected_by: str | None = None
    #: `git` while git controls the project: a change of its protection and its delete are then refused to everyone but the
    #: identity that applies the git declaration.
    managed_by: Literal["git", "self"] = "self"


class ProjectListing(BaseModel):
    """A page of the projects the caller may see. `page_token` continues the listing and is null on the last page."""

    projects: list[ProjectResponse]
    page_token: str | None = None


class CreateProjectRequest(RequestBody):
    """A project to create."""

    id: str
    #: The person who becomes the project's admin. Required when a service account creates the project, since it never
    #: becomes the admin itself. Refused from a person, who becomes the admin, and with `managed_by: git`.
    admin: str | None = None
    #: `git` puts the project under git's control: only the identity that applies the git declaration may send it, and from
    #: then on only that identity may change the project. A project that exists and is not git's is refused 409, unless
    #: `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a project that exists and is not git's, as it is. Only with `managed_by: git`.
    adopt: bool = False

    @model_validator(mode="after")
    def _a_declared_create_names_no_admin_and_only_it_adopts(self) -> Self:
        if self.managed_by is None and self.adopt:
            raise ValueError("`adopt` takes a project over for git, so it is sent only with `managed_by: git`")
        if self.managed_by is not None and self.admin is not None:
            raise ValueError("a project git declares names no `admin`: its admins are the grants git declares on it")
        return self


class DeleteProjectResponse(BaseModel):
    """The deleted project, and how many grants were revoked with it."""

    project: str
    tuples_revoked: int


#: What changed in a range of versions. `deleted` is read from the range's transactions, since a scan of the table does not
#: find those rows; the other two are filters on the row version columns.
type ChangeKind = Literal["inserted", "updated", "deleted"]


class TableChangesRequest(RequestBody):
    """Which changes to read: those after `begin_version`, up to and including `end_version`.

    Without `end_version` it reads to the latest version. One request answers one `kind`; to follow a table, read all three for
    the same range. `branch` names the branch to read, the main one when absent.
    """

    begin_version: int
    end_version: int | None = None
    kind: ChangeKind = "inserted"
    columns: list[str] | None = None
    branch: str | None = None
