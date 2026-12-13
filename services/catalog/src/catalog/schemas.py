"""Catalog wire schemas — the request/response + value Pydantic models the API exposes.

Gathered here instead of scattered inline across the endpoint
modules, so the wire contract has one home and the endpoints stay routing-only. Grouped by concern. Class
names are the OpenAPI schema names, so they are preserved verbatim on any move.

Domain value objects that are NOT wire schemas stay where they belong: ``VendedSession`` in ``core/vending``
(a vend as the catalog holds it, its secret and session token typed secret, [[LH-072]]) and ``InputPin`` in
``core/lineage_emit`` (a lineage-emit input reference).
"""

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer, WithJsonSchema, field_validator, model_validator

from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.owed_rows import EventTopic
from lakehouse.lancekit.features import TableFileFormat
from lakehouse.records.maintenance_due import CompactionDue, IndexDue, MaintenanceJob
from lakehouse.records.maintenance_outcomes import FailedStep, PassOutcomeRecord
from lakehouse.records.warehouse_records import DeleteMode, WarehouseRecord, WarehouseStatus


#: An instant a registry record keeps as ``datetime.isoformat`` text, served as that text (``+00:00`` for UTC, where an
#: ``AwareDatetime`` field serializes ``Z``), so what a record holds and what its door answers are one string. An
#: assignment rather than a ``type`` statement: the statement would make it a named schema, where a timestamp is an
#: inline date-time string.
StoredInstant = Annotated[
    AwareDatetime,
    PlainSerializer(datetime.isoformat, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


#: Text the catalog's database can store: Postgres keeps no NUL character in ``text`` or ``jsonb``, so a door refuses one
#: as the input it is, before a write the database would refuse.
STORABLE_TEXT: Final = r"^[^\x00]*$"


class RequestBody(BaseModel):
    """The body of a request to one of rask's own doors, which refuses a field it does not define.

    A field the door does not define is refused 400 (code 13) naming it, never ignored: a misspelled bound
    (``retain_version``) read as absent would apply a default the caller never chose, and the request would answer as if
    it had been understood. The spec's request models are the installed ``lance_namespace``'s, not these.
    """

    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- #
# Access review / simulation / grant / graph (#51 / #68 / #72 / #81)
# --------------------------------------------------------------------------- #


class RelationGrants(BaseModel):
    """One ``can_*`` action and every user subject holding it (``"*"`` = a public wildcard grant)."""

    relation: str
    users: list[str]
    #: True when OpenFGA's ``listUsersMaxResults`` cap was hit, so ``users`` is a PREFIX of the holders,
    #: not the set. Per-relation because the cap applies per call: on a wide object one relation can be
    #: complete while its neighbour is cut off, and a response-level flag would smear that distinction.
    #: An access review that silently returns 1000 of 1500 holders is worse than one that refuses —
    #: the reviewer concludes the other 500 have no grant. The admin door
    #: (``AccessListUsersResponse.truncated``) has carried this since it shipped; this is the same flag
    #: on the PER-OBJECT review, which is the surface a human actually reads (diff2 F10 item 8).
    truncated: bool = False


class AccessListResponse(BaseModel):
    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    grants: list[RelationGrants]
    #: True when ANY relation above was truncated — a roll-up so a caller can spot an incomplete review
    #: without walking the list. The per-relation flags say WHICH.
    truncated: bool = False


class ManagedAccessRequest(RequestBody):
    """Turn managed access on or off for one container."""

    enabled: bool


class ManagedAccessResponse(BaseModel):
    """The container and the state of its flag after the write.

    Echoes the resolved state rather than the request, so a caller learns the outcome even when the
    write was a no-op (the flag was already in the asked-for state).
    """

    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    managed_access: bool


class MyPermissionsResponse(BaseModel):
    """What the CALLING subject may do on one object — every ``can_*`` the model defines, answered
    for them alone.

    Deliberately not a projection of :class:`AccessListResponse`. That one enumerates *who holds
    what*, which discloses principals and therefore clears the owner bar; this one answers "what may
    **I** do here", which discloses nothing about anyone else and must stay reachable by the reader
    it is describing. Same relation set, answered by Check (one BatchCheck) instead of ListUsers, and no
    ``user`` parameter — a self-view that accepts a subject IS the enumeration question wearing a
    different name.
    """

    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    subject: str
    permissions: dict[str, bool]


#: The most (relation, object) questions one batch self-view asks: what one BatchCheck wave of OpenFGA answers
#: (`lakehouse.governed.fga_reads`), and a page of a console's rows with every action each offers.
MOST_SELF_VIEW_QUESTIONS: Final = 1000

#: The kinds of object a caller may ask its own permissions on, each as its own self-view door takes it.
type SelfViewKind = Literal["table", "namespace", "warehouse", "project", "classification"]


class SelfViewItem(RequestBody):
    """One object the caller asks about: a table or namespace by its name, a warehouse, project or classification label
    by its id, and the ``can_*`` actions asked, every one the model defines on the kind when none are named."""

    kind: SelfViewKind
    id: str
    relations: list[str] | None = Field(default=None, min_length=1)


class MyPermissionsBatchRequest(RequestBody):
    """The objects the caller asks its own permissions on, at most ``MOST_SELF_VIEW_QUESTIONS`` (relation, object) pairs
    in all, each object's visibility (``can_get_metadata``, a project's ``member``) counted among them where its item
    does not ask it."""

    items: list[SelfViewItem] = Field(min_length=1, max_length=MOST_SELF_VIEW_QUESTIONS)


class ObjectPermissions(BaseModel):
    """The caller's verdict on each action asked about one object, keyed as the request named it. Every action is
    ``false`` on an object the caller may not see, and on a name no object holds, alike."""

    kind: SelfViewKind
    id: str
    permissions: dict[str, bool]


class MyPermissionsBatchResponse(BaseModel):
    """The caller's verdicts, one entry per item asked, in the order asked."""

    results: list[ObjectPermissions]


#: The kinds of object a grant listing of a project, a warehouse or a namespace names.
type GrantKind = Literal["project", "role", "warehouse", "namespace", "table"]


class ScopedGrant(BaseModel):
    """One tuple granting ``relation`` on ``object`` to ``user``, as the store holds it."""

    kind: GrantKind
    #: The object as OpenFGA holds it: a table or namespace by its uuid (``table:<uuid>``), anything else by its id.
    object: str
    #: The name it holds now: a table's or namespace's catalog id, a role's name, a project's or warehouse's id.
    name: str
    #: The subject as the store holds it, a principal's ``user:<key>`` percent-encoded or a userset as written, which a
    #: revoke sends back.
    user: str
    relation: str


class ScopedGrantPage(BaseModel):
    """A page of grants, ordered by object and ending at an object's last grant, and the token that resumes the listing
    after that object; no token once the listing is done."""

    grants: list[ScopedGrant]
    page_token: str | None = None


class AccessCheckRequest(RequestBody):
    """A simulated authorization question — does ``user`` hold ``relation`` on this object?

    ``user`` is a principal (``<idp-id>~<subject>``, asked as its ``user:``), the wildcard ``user:*``, or a userset whose
    relation a user can hold (``role:<id>#assignee``), asked as one member of it holding nothing else: what the role's
    assignees hold by being assignees. A userset whose relation takes no user is refused 400."""

    user: str
    relation: str


class AccessCheckResponse(BaseModel):
    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    user: str
    relation: str
    allowed: bool


class AccessGrantRequest(RequestBody):
    """Grant or revoke ONE base rung to a subject. ``user`` may be a bare id (``alice`` → ``user:alice``)
    or a fully-qualified userset (``role:<id>#assignee``); ``relation`` must
    be a grantable base rung the compiled model defines on the type (owner/writer/reader/maintainer) — never
    a derived ``can_*`` action nor the structural ``parent`` edge."""

    user: str
    relation: str


class AccessGrantResponse(BaseModel):
    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    user: str
    relation: str
    granted: bool  # True after a grant, False after a revoke — the resulting state of the tuple
    #: Whether this request changed what the store holds: a grant of a rung the subject lacked, or a revoke of one it
    #: held. The declaring identity reads a repeat grant answered ``False`` as its own grant still standing, and one
    #: answered ``True`` as a grant that was gone behind the declaration.
    changed: bool


class TupleCondition(RequestBody):
    """A CEL condition attached to a grant, with the parameters that ride the TUPLE.

    For the model's ``non_expired_grant`` that is ``grant_time`` + ``grant_duration`` — the window.
    ``current_time`` is deliberately NOT here: the clock belongs to the caller and is supplied per
    check, so a grant cannot pin the present moment at the instant it was written."""

    name: str
    context: dict[str, Any] = Field(default_factory=dict)


class AccessTuple(RequestBody):
    """One raw relationship tuple, verbatim (``user`` is a full subject — ``user:<id>`` or a userset like
    ``role:<id>#assignee``). The estate-admin tuple API's unit: the read page lists these, write/delete take
    one as the body and echo it back, and a check verdict carries the exact tuple it probed."""

    user: str
    relation: str
    object: str
    condition: TupleCondition | None = None
    """Present when the grant is TIME-BOXED (or otherwise conditional). ``None`` is a permanent grant —
    and the distinction has to survive the read path, or an expiring grant renders as forever."""


class NamedAccessTuple(AccessTuple):
    """A tuple as the estate admin's doors answer it: ``name`` is the name its table or namespace object holds now,
    beside ``object``, which names its uuid ([[LH-591]]); ``None`` for any other object and for one no name holds."""

    name: str | None = None


class AccessTuplesPage(BaseModel):
    """One page of the raw tuple listing. ``continuation`` is the OpenFGA Read token for the next page —
    ``null`` on the last page."""

    tuples: list[NamedAccessTuple]
    continuation: str | None


class PrincipalRecord(BaseModel):
    """A principal the estate admin offboarded ([[LH-233]]): who it was, who removed it and when."""

    principal: str
    #: ``service`` for a principal the cluster's service-account issuer vouched for, else ``person``.
    kind: Literal["person", "service"]
    deleted_at: AwareDatetime
    #: The estate admin's principal that ran the door.
    deleted_by: str


class PrincipalDeleted(BaseModel):
    """What one run of the offboarding door did: the record, and how many tuples naming the principal it revoked."""

    record: PrincipalRecord
    revoked: int


class AccessModelResponse(BaseModel):
    """The authorization model: the checked-in ``model.fga`` DSL text and the model id the catalog's
    checks are pinned to."""

    dsl: str
    authorization_model_id: str
    conditions: dict[str, dict[str, str]] = Field(default_factory=dict)
    """``{condition: {parameter: type}}`` — e.g. ``{"non_expired_grant": {"grant_time": "timestamp",
    "grant_duration": "duration", "current_time": "timestamp"}}``.

    Served so a client can render TYPED inputs for a conditional grant instead of a free-text box. The
    alternative is a hand-kept copy in the frontend, which drifts from the model the moment a parameter
    is added — and a missing operand is not a soft failure: the CEL expression errors, OpenFGA 400s, and
    this API's fail-closed handling turns that into a 503."""


class AccessCheckBody(AccessTuple):
    """A check, plus the runtime ``context`` any CONDITION on the path needs (``current_time`` for
    ``non_expired_grant``). A userset ``user`` (``role:<id>#assignee``) is asked as one member of it holding nothing
    else, the subject every door checks; a userset whose relation takes no user is refused 400.

    Separate from :class:`AccessTuple` because context is a property of the QUESTION, not of the stored
    fact — the tuple carries the window, the caller carries the clock."""

    context: dict[str, Any] = Field(default_factory=dict)


class AccessCheckResult(BaseModel):
    """The estate-admin check verdict: ``checked`` echoes the exact resolved tuple that was probed (the
    ``user`` after bare-id → ``user:<id>`` resolution), so a verdict can never be misread against a
    different subject than the one OpenFGA saw."""

    allowed: bool
    checked: NamedAccessTuple


class AccessListObjectsRequest(RequestBody):
    """ "What can this subject reach?" — every object of ``type`` on which ``user`` holds ``relation``.
    ``user`` is a principal (``<idp-id>~<subject>``), a full subject, or a userset whose relation a user can hold,
    asked as one member of it holding nothing else; a userset whose relation takes no user is refused 400."""

    user: str
    relation: str
    type: str


class AccessListObjectsResponse(BaseModel):
    """The objects the subject reaches, plus the RESOLVED query that produced them — echoed for the same
    reason ``AccessCheckResult.checked`` is: a result read against a different subject than OpenFGA saw
    is worse than no result."""

    objects: list[str]
    user: str
    relation: str
    type: str
    #: True when OpenFGA stopped at its ListObjects ceiling, so ``objects`` is a part of what the subject reaches, not
    #: all of it: a reach review that reads a cut answer as whole concludes the rest is out of reach.
    truncated: bool = False
    #: The name each table or namespace object in ``objects`` holds now ([[LH-591]]); an object no name holds is absent.
    names: dict[str, str] = Field(default_factory=dict)


class AccessListUsersRequest(RequestBody):
    """ "Who can do this?" — every subject holding ``relation`` on ``object``. The inverse of
    :class:`AccessListObjectsRequest`, and the blast-radius primitive before a revoke.

    ``user_type`` (+ ``user_relation``) picks WHICH subject kind to enumerate; OpenFGA takes exactly one
    filter per call, so ``role``/``assignee`` is a different question from ``user``, not a superset. A userset is
    listed only where one member of it, holding nothing else, holds ``relation``; a ``user_relation`` that takes no
    user is refused 400.
    """

    object: str
    relation: str
    user_type: str = "user"
    user_relation: str | None = None


class AccessListUsersResponse(BaseModel):
    """The effective subject set (ListUsers EXPANDS the model — role assignees and the
    parent cascade are included, so this is effective access, not stored tuples). ``"*"`` is a public
    wildcard. ``truncated`` flags the server's silent ``listUsersMaxResults`` ceiling: an under-reported
    access review must never read as a complete one."""

    users: list[str]
    object: str
    #: The name ``object`` holds now, when it is a table or a namespace ([[LH-591]]).
    name: str | None = None
    relation: str
    user_type: str
    user_relation: str | None = None
    truncated: bool


class AccessExpandTupleToUserset(BaseModel):
    """A ``X from Y`` edge: ``tupleset`` is the relation walked (e.g. ``namespace:db1#parent``) and
    ``computed`` the relations read on whatever it points at."""

    tupleset: str | None = None
    computed: list[str] = Field(default_factory=list)


class AccessExpandLeaf(BaseModel):
    """A terminal of the userset tree — exactly one of the three is populated. ``users`` are literal
    subjects, ``computed`` a same-object rung (``owner`` implying ``writer``), ``tuple_to_userset`` the
    hop to a parent object."""

    users: list[str] | None = None
    computed: str | None = None
    tuple_to_userset: AccessExpandTupleToUserset | None = None
    expanded: list[AccessExpandNode] | None = None
    """The leaf's continuation, resolved: the rung this one implies, or the parent objects the
    ``X from Y`` hop lands on. ``None`` means "not followed", not "leads nowhere"."""
    continues: bool | None = None
    """This leaf goes further but the depth budget stopped here. The pair (``expanded`` absent,
    ``continues`` true) is what lets a client offer "expand further" instead of drawing a dead end
    that is not one — and it is decided before any round trip, so asking costs nothing."""


class AccessExpandNode(BaseModel):
    """One node of the OpenFGA userset tree, keeping the model's own vocabulary. Flattening ``union`` /
    ``intersection`` / ``difference`` away would discard precisely the operator that explains a
    surprising grant, so the shape is preserved verbatim. ``truncated`` marks a depth-capped branch."""

    name: str | None = None
    leaf: AccessExpandLeaf | None = None
    union: list[AccessExpandNode] | None = None
    intersection: list[AccessExpandNode] | None = None
    difference: AccessExpandDifference | None = None
    truncated: bool | None = None
    """The walk hit the depth ceiling here — the chain continues, this response just stops."""
    cycle: bool | None = None
    """This ``object#relation`` was already visited on this walk (``namespace`` self-nests, so a tuple
    misconfiguration can make one). Marked, never silently pruned — a loop IS the finding."""


class AccessExpandDifference(BaseModel):
    """``base but not subtract`` — the exclusion operator, the one shape a tuple table cannot show."""

    base: AccessExpandNode | None = None
    subtract: AccessExpandNode | None = None


class AccessSimulateRequest(RequestBody):
    """ "Would this grant do what I think?" — a Check evaluated AS IF ``hypothetical`` existed.

    Nothing is written. The model is concentric, so a grant three levels up cascades to every child;
    predicting that by reading the DSL is exactly the reasoning people get wrong, and today the only
    way to find out is to write the tuple and look. A userset ``user`` is asked as one member of it holding nothing
    else, as the check is.
    """

    user: str
    relation: str
    object: str
    hypothetical: list[AccessTuple] = Field(
        default_factory=list,
        max_length=10,
        description="Tuples to pretend exist. Capped — a Check is not a bulk what-if engine.",
    )


class AccessSimulateResult(BaseModel):
    """The DELTA, not the verdict.

    ``allowed`` alone cannot be acted on: a grant that changes nothing and a grant that unlocks access
    both answer true. ``baseline`` is the same Check WITHOUT the hypothesis, so the caller can say
    "this grant is what changes the answer" — or "this grant is a no-op", which is the more common and
    more useful finding.
    """

    allowed: bool
    baseline: bool
    checked: NamedAccessTuple
    hypothetical: list[AccessTuple]


class AccessExpandRequest(RequestBody):
    """ "Why does this resolve?" — the userset tree for ``relation`` on ``object``.

    ``depth`` counts hops: 1 is a plain OpenFGA Expand (one level, the faithful primitive), higher
    follows ``computed`` rungs and ``X from Y`` edges through the cascade. Clamped server-side.
    """

    object: str
    relation: str
    depth: int = Field(default=1, ge=1, le=6)


class AccessExpandResponse(BaseModel):
    """The derivation of ``relation`` on ``object``: HOW the grant is composed, not whether it holds.

    ``tree`` is empty when the relation resolves to nothing on this object — an empty tree and an
    unavailable store are different answers, and the latter is a 503, never an empty tree.
    """

    tree: AccessExpandNode | None = None
    object: str
    #: The name ``object`` holds now, when it is a table or a namespace ([[LH-591]]).
    name: str | None = None
    relation: str
    depth: int
    """Hops actually requested (clamped server-side). 1 is a plain Expand; higher follows the cascade."""


class GraphNode(BaseModel):
    """One node in the authorization graph — an FGA object or subject. ``type`` is the FGA type
    (user/role/table/namespace/warehouse/project), ``label`` the id without its ``type:`` prefix."""

    id: str
    type: str
    label: str


class GraphEdge(BaseModel):
    """A relation edge: ``source`` holds ``relation`` on ``target`` (a grant), or an object's ``parent``
    edge pointing at its container (``target`` is the parent object)."""

    source: str
    target: str
    relation: str


class AccessGraphResponse(BaseModel):
    object: str
    #: The table's or namespace's name beside ``object``, which names its uuid ([[LH-524]]); ``None`` for any other object.
    name: str | None = None
    nodes: list[GraphNode]
    edges: list[GraphEdge]


# --------------------------------------------------------------------------- #
# On-demand maintenance — GC + compaction (#75 / #76)
# --------------------------------------------------------------------------- #


class GcRequest(RequestBody):
    """The GC bounds — a version is reclaimable only if it clears BOTH given bounds (older than
    ``retention_days`` AND outside the most-recent ``retain_versions``). At least one is required."""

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
    """One table a compaction or an index optimize is due on, as its maintenance pass measured it (ADR 0162)."""

    #: The table's name now, or the name the record kept when the table is gone.
    table: str
    #: The table's uuid (ADR 0173 §11), which the record is kept under.
    uuid: str
    version: int
    #: What Lance's planner would rewrite under the winning policy; ``None`` when no compaction is due.
    compaction: CompactionDue | None = None
    indices: list[IndexDue] = Field(default_factory=list)
    #: Lance's own maintenance jobs that clear what is due, in the order a backend runs them, each naming the table as
    #: ``table`` does: the job format of Lance's own maintenance skill, which a backend opens through the namespace
    #: and commits through ``version/create`` (``docs/MAINTENANCE-JOBS.md``).
    jobs: list[MaintenanceJob] = Field(default_factory=list)
    #: The policy record that governed the evaluation, ``None`` when none matched.
    policy: str | None = None
    evaluated_at: AwareDatetime


class MaintenanceDueResponse(BaseModel):
    """A page of :class:`DueTable`, in table order; ``page_token`` continues it."""

    tables: list[DueTable]
    page_token: str | None = None


class ErasureRequest(RequestBody):
    """What to erase, and how much history the caller means to take with it ([[LH-073]], [[LH-493]])."""

    #: The rows to remove, as a Lance filter expression — the same dialect `delete_from_table` takes.
    predicate: str
    #: How much version history to KEEP, in days, held on the obligation and applied by every verification of it.
    #: DEFAULTS TO NONE, which is the opposite of every other retention knob in the estate and is the point: an
    #: erasure that leaves the subject readable at an old version has not erased them, so a caller preserving
    #: unrelated history opts INTO it rather than having to remember to opt out.
    retain_days: Annotated[int, Field(ge=0, le=36500)] = 0
    #: The erasure obligation, on a table this one was derived from, that this one follows ([[LH-332]]): that obligation is
    #: held open until every table derived from its table holds one following it, directly or through a chain. It must
    #: name an obligation the catalog recorded.
    follows: str | None = None


class ErasureVerifyRequest(RequestBody):
    """The predicate an erasure obligation was recorded with, which the catalog holds only as a digest ([[LH-493]])."""

    predicate: str


# --------------------------------------------------------------------------- #
# Maintenance policy (#50 / #76)
# --------------------------------------------------------------------------- #


#: How a compaction moves a table's bytes: Lance's re-encode, or a binary copy tried with a fallback or forced.
type RepackMode = Literal["reencode", "try_binary_copy", "force_binary_copy"]


class PolicyRequest(RequestBody):
    """The maintenance policy for one table, namespace or project — every field optional-with-defaults.

    ``retention_days`` / ``retain_versions`` override the sweep's global old-version cleanup (Lance
    keeps tag-pinned versions regardless); ``compact_enabled=False`` opts the target out of maintenance
    entirely; ``compact_interval_hours`` bounds how often the sweep maintains it.

    **Resolution is WINNER-TAKES-ALL, not field-by-field.** An exact table match shadows the namespace
    record which shadows the project record — the winning record supplies EVERY field, and a field the
    winner leaves unset falls to the sweep's global default rather than to the record it shadowed.
    Any surface that displays an effective policy has to say so: an inherited value rendered
    identically to a set one is how nobody can tell what is actually governing their data.
    """

    retention_days: int | None = Field(default=None, ge=1, le=3650)
    retain_versions: int | None = Field(default=None, ge=1, le=100_000)
    compact_enabled: bool = True
    compact_interval_hours: int | None = Field(default=None, ge=1, le=8760)
    # #76 compaction target-size tuning: the target rows per compacted fragment the sweep passes to
    # `compact_files` (Lance's `delta.targetFileSize` analog). None → Lance's default fragment sizing.
    #
    # Sizing is a real tradeoff, not a knob to leave alone: manifest work scales with fragment COUNT,
    # while conflict detection is PER-FRAGMENT — so a table under many concurrent updates/deletes/
    # merge_inserts wants MORE, smaller fragments, and a scan-heavy
    # table wants fewer, larger ones. A policy per table or namespace is the point: page-image rows are ~1.8 MB,
    # feature rows are not, and one value cannot be right for both.
    target_rows_per_fragment: int | None = Field(default=None, ge=1024, le=10_000_000)
    # Per-OPERATION opt-outs. `compact_enabled` historically gated the whole pass; these split the
    # ordered per-dataset pass into its three real steps, because they have different costs and
    # different risks. The ORDER is fixed and not configurable — compact, then optimize indices
    # (compaction leaves its new fragments unindexed), then cleanup LAST, because it reclaims the
    # superseded versions both earlier steps produced, in one pass.
    cleanup_enabled: bool = True
    optimize_indices_enabled: bool = True
    # The sweep's READ batch, passed to `compact_files`. Lance's default is 8192 ROWS, and rows are
    # not a unit of memory: against page-image rows (~1.8 MB each, measured) 8192 rows is
    # ~15 GB *per compute thread* — the default is safe for feature tables and ruinous for a blob
    # table. A policy per table or namespace is the whole point, exactly as with `target_rows_per_fragment`. None → Lance's
    # default, which is correct wherever rows are small.
    scan_batch_size: int | None = Field(default=None, ge=1, le=8192)
    # The same ceiling expressed in BYTES rather than rows — pylance 11's `max_source_bytes`, a bound
    # on the compaction PASS instead of on a read chunk. Per policy for the reason above: a table whose
    # rows turn out larger than whoever set the row count assumed is precisely how the read bound gets
    # away from you, and this one does not depend on knowing the row size. None → the sweep's default.
    # The range is `MaintenanceSettings.max_source_bytes`'s, which states the ceiling's reason.
    max_source_bytes: int | None = Field(default=None, ge=1024 * 1024, le=1024 * 1024 * 1024)
    # HOW this table's bytes move. Per policy for the same reason the two bounds above are: a table of
    # uniformly-encoded fragments can binary-copy where a table that has evolved its schema cannot, and
    # `try_binary_copy` falls back rather than failing. None = Lance's re-encode, today's behaviour.
    repack_mode: RepackMode | None = None
    # NO FIELD hands version reclamation to Lance's commit-path auto-cleanup (`lance.auto_cleanup.*`).
    # That lane deletes inside whichever writer commits, past a legal hold and a protected base and with
    # no record, so the sweep is the one reclaimer and disarms those keys on every tick ([[LH-245]]).
    # "Lance's default" for a field left unset holds because no writer sets Lance's own compaction config
    # (`lance.compaction.*`), which a plan naming no option reads: `version/create`, every property door, the register
    # door and the restore door refuse those keys ([[LH-538]]), so this record alone plans a table's compaction.
    # #60 — the columns this target's queries DEPEND ON having an index for. Reporting only: the sweep
    # never builds or drops an index, it says when one it expected is absent.
    #
    # Opt-in by necessity rather than by taste. Without a declared expectation there is no way to tell
    # "this column was never indexed" from "this column lost its index", and reporting every unindexed
    # column in a wide table is noise nobody reads — so `inspect_indices` asks for the columns a policy
    # names and checks the other three #60 states unconditionally.
    #
    # It had no way to be named until 2026-08-16. `compact_one(index_columns=…)` existed, no caller ever
    # supplied it, and no policy field carried it, so the dropped-index check was unreachable by
    # construction while its docstring promised "a policy that names the columns it depends on gets a
    # real answer". A dropped index makes `optimize_indices()` a successful no-op — the pass stays green
    # while every query on that column falls back to a full scan — which is exactly the silent-degradation
    # class this whole report exists to surface.
    index_columns: list[Annotated[str, Field(pattern=STORABLE_TEXT)]] | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        # Gate on what was PROVIDED, not on value-equality with defaults: an explicit
        # ``{"compact_enabled": true}`` is meaningful (a table-level re-enable under a disabled
        # namespace policy — the exact-table match shadows the namespace record), so only a body
        # that sets nothing at all is refused.
        if not self.model_fields_set:
            raise ValueError("an empty policy changes nothing — set a field or delete the policy")
        return self


#: The three rungs a maintenance policy is kept on.
type PolicyKind = Literal["table", "namespace", "project"]


class PolicyResponse(BaseModel):
    # The policy fields must mirror PolicyRequest — model_validate ignores extras, so a request field
    # missing here would be silently dropped from every response.
    kind: PolicyKind
    #: The table's or namespace's name as the door was addressed (as the record kept it, in a listing), or the project id.
    id: str
    #: The uuid of the table or namespace the record is kept for (ADR 0173 §8); None for a project record.
    uuid: str | None = None
    # #84 project-level records match by bucket (their warehouse buckets, resolved at set time). None for
    # table/namespace records.
    buckets: list[str] | None = None
    retention_days: int | None = None
    retain_versions: int | None = None
    compact_enabled: bool = True
    compact_interval_hours: int | None = None
    target_rows_per_fragment: int | None = None
    # These four were MISSING while PolicyRequest accepted them, and the omission was destructive
    # rather than cosmetic: `put_policy` overwrites the whole record, so a client that read a policy,
    # edited one field and sent it back wrote NULL over every field the response never mentioned —
    # silently removing the compaction memory bound and turning the step flags back on.
    cleanup_enabled: bool = True
    optimize_indices_enabled: bool = True
    scan_batch_size: int | None = None
    max_source_bytes: int | None = None
    repack_mode: RepackMode | None = None
    #: A record is kept for the object; a describe of an object that holds none answers :class:`PolicyUnset`. Required,
    #: with no default, so the schema marks it on both answers and a typed client narrows the union on it.
    set: Literal[True]


class PolicyUnset(BaseModel):
    """What a policy describe answers for an object that holds no maintenance policy: the object, and ``set`` false.

    The object stands: its door refuses a missing or hidden one before the policy is read, by resolving a table's or
    namespace's name and by reading a project's registry record. Lance's error codes name only missing objects (code 4
    says the table does not exist), so an absent setting is an answer, not an error.
    """

    kind: PolicyKind
    #: The table's or namespace's name as the door was addressed, or the project id.
    id: str
    #: The uuid of the table or namespace (ADR 0173 §8); None for a project.
    uuid: str | None = None
    set: Literal[False]


class PolicyDeleteResponse(BaseModel):
    status: Literal["deleted"]
    kind: PolicyKind
    id: str


class ProjectPoliciesResponse(BaseModel):
    """Every maintenance policy record governing data inside ONE project (#65) — the tenant-scoped VIEW.

    ``set``/``describe``/``delete`` answer for a single object each; nothing could ever enumerate what is
    actually in force across a tenant, so a project admin could not tell which of their namespaces or
    tables carries a retention override without already knowing its id. This is that read.

    ``buckets`` and ``warehouses`` are the SCOPE the listing was computed from — the project's warehouses and
    their buckets — reported so a surprising list can be explained without a second call. A table or namespace
    record is in scope when its name begins with one of those warehouses.

    **Resolution is winner-takes-all** (``PolicyRequest``): a table record shadows a namespace record
    shadows the project record, and the winner supplies EVERY field. These records are what EXISTS, not
    what governs any one dataset — a surface that renders them as an effective, merged policy is lying.
    """

    project: str
    buckets: list[str]
    warehouses: list[str]
    policies: list[PolicyResponse]


# --------------------------------------------------------------------------- #
# Warehouse provisioning (catalog-parity control plane)
# --------------------------------------------------------------------------- #


class DeleteProfile(RequestBody):
    """What a drop under a warehouse does (ADR 0146): ``hard`` destroys the table at once; ``soft`` keeps it
    recoverable for ``grace_days``, after which its grants are revoked and its bytes wait for the purge; ``estate``
    clears the warehouse's own profile, so it takes the estate's ``LANCE_TRASH_GRACE_DAYS``."""

    mode: DeleteMode
    #: Days a soft drop stays recoverable, a fraction allowed; set for ``soft`` and only for it.
    grace_days: float | None = Field(default=None, gt=0, le=365)

    @model_validator(mode="after")
    def _grace_matches_mode(self) -> Self:
        if (self.mode is DeleteMode.SOFT) != (self.grace_days is not None):
            raise ValueError("a soft delete profile names its grace_days, and a hard one names none")
        return self


class CreateWarehouseRequest(RequestBody):
    id: str
    project: str
    bucket: str | None = None  # defaults to the id (a warehouse = one bucket)
    #: Deletion protection as the declaration states it ([[LH-548]]): `true` arms it and `false` clears it, so a
    #: re-POST converges on what it declares either way. Absent leaves it as it stands, so a declaration that never
    #: names it leaves it to `POST /management/v1/warehouses/{warehouse_id}/protection`; a new warehouse is then
    #: unprotected, its record carrying no `protected` key.
    protected: bool | None = None
    # THE PROJECT'S PRIMARY WAREHOUSE, a mark the operator sets for whoever picks one of a project's several active
    # warehouses. Recorded and read back, never routed by: a name's first segment names its warehouse ([[LH-593]]).
    # Absent (default) keeps every existing record byte-identical; a re-POST carries an existing flag forward.
    primary: bool = False
    # [[LH-067]] THE OBJECT STORE THIS WAREHOUSE'S BUCKET LIVES AT. Absent (default) means the estate's
    # and keeps existing records byte-identical; an explicit empty string re-points a record at the
    # estate's. Any other store is refused 400 ([[LH-205]]): the catalog signs every connection with the
    # estate's own key pair and consumes no per-warehouse credential, so admitting one would sign that
    # key toward a host the caller chose. A respelling of the estate's endpoint is the estate's.
    #
    # NON-SECRET, and there is deliberately no credential beside it. Material never travels in a
    # record; the estate signs with its ServiceAccount token and holds no S3 key (ADR 0170), and a
    # second store's key belongs in the secret store with the record naming a reference.
    endpoint: str | None = None
    #: What a drop under this warehouse does. Absent means unchanged on a re-POST, and the estate's
    #: `LANCE_TRASH_GRACE_DAYS` on a warehouse that never named one; `{"mode": "estate"}` returns a
    #: warehouse to the estate's, so a declaration that drops its profile converges by naming that.
    delete_profile: DeleteProfile | None = None
    #: `git` declares the warehouse as git's (ADR 0235), which only the identity that reconciles the estate's declaration
    #: may: its doors then admit that identity alone, and the create grants its caller nothing. A warehouse that stands
    #: and git does not declare is refused 409 and left as it stood, unless `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a warehouse that stands and git does not declare; the fields this create names converge on it. Only with
    #: `managed_by: git`.
    adopt: bool = False
    #: Take over a bucket that stands in the store and carries no warehouse's mark, writing this warehouse's on it. A
    #: bucket the catalog did not make may hold anyone's bytes, so this asks `can_adopt_bucket` on the estate root. A
    #: bucket marked as another warehouse's is refused whatever this says.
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
    #: True while the warehouse's delete is refused without `force=true`; absent while it is unprotected.
    protected: bool | None = None
    #: Who armed the protection (the OpenFGA user they are, `system:declaration`, or `anonymous` where no caller was
    #: verified), so a refused delete can be traced to its armer ([[LH-548]]); None while unprotected.
    protected_by: str | None = None
    #: True on the warehouse its project marked primary, so an operator reads back which one they marked; absent on the
    #: others.
    primary: bool | None = None
    #: The object store the warehouse is reached at ([[LH-067]]), where a create named it: "which store" is the field
    #: whose being wrong looks like a missing table rather than like misconfiguration. Absent for the estate's.
    endpoint: str | None = None
    created_at: StoredInstant
    # `git` while git declares the warehouse ([[XC-213]]): its doors then refuse a change to its status, protection,
    # delete profile and its delete, which the declaration owns. `self` for a warehouse its own doors manage.
    managed_by: Literal["git", "self"] = "self"
    #: The warehouse's own delete profile; None where it takes the estate's.
    delete_profile: DeleteProfile | None = None

    @classmethod
    def of(cls, record: WarehouseRecord) -> Self:
        """The answer a door gives for the warehouse ``record``."""
        mode = record.delete_mode
        return cls(
            id=record.id,
            bucket=record.bucket,
            root_uri=record.root_uri,
            project=record.project,
            status=record.status,
            protected=True if record.protected else None,
            protected_by=record.protected_by,
            primary=True if record.primary else None,
            endpoint=record.endpoint,
            created_at=record.created_at,
            managed_by="git" if record.managed_by == "git" else "self",
            delete_profile=None if mode in (None, DeleteMode.ESTATE) else DeleteProfile(mode=mode, grace_days=record.trash_grace_days),
        )


class WarehouseListing(BaseModel):
    """A page of the warehouses the caller may see, and the token that resumes the listing after it; no token once the
    listing is done."""

    warehouses: list[WarehouseResponse]
    page_token: str | None = None


class VendedCredentials(BaseModel):
    """Scoped storage credentials for one table at one tier.

    ``storage_options`` is consumed directly by pylance / the LanceDB SDK /
    object_store. ``expires_at_millis`` is when the client must refresh
    (``None`` for long-lived static keys).
    """

    storage_options: dict[str, str]
    expires_at_millis: int | None = None


#: Whether a vend issued a credential (``direct``) or none, the client reading through the data doors (``server_mediated``).
type VendMode = Literal["direct", "server_mediated"]


class CredentialResponse(BaseModel):
    """The vending result. ``mode="direct"`` carries scoped ``credentials``; ``mode="server_mediated"``
    means no credential was issued (Mode B / unknown bucket) — the client uses the data endpoints.

    ``location`` + ``read_version`` give a direct writer its write TARGET and the version its commit follows in
    one round-trip: the client writes under ``location`` and stages its commit, which the catalog finalizes
    through the spec's ``CreateTableVersion`` (ADR 0157)."""

    mode: VendMode
    credentials: VendedCredentials | None = None
    location: str | None = None
    read_version: int | None = None
    #: The vended ref's data file version and stable-row-id setting, which every file a writer stages must match, or
    #: ``version/create`` refuses the commit ([[LH-260]]); for a table holding no committed version, the format its first
    #: commit must carry. The table vend door answers it in every mode; a trash reclaim session, which writes nothing,
    #: answers none.
    file_format: TableFileFormat | None = None


class RefusedEventSummary(BaseModel):
    """One event the catalog owes the bus and the bus can never take, as the refused events door lists it."""

    #: The envelope's id, the message id it goes out under, and what a retry names.
    event_id: str
    #: The lane it goes on: ``control`` or ``lineage``.
    topic: EventTopic
    #: The envelope's type and subject, when the row holds an envelope that names them.
    type: str | None = None
    subject: str | None = None
    #: Why the bus or the relay's check refused it, beginning with the reason's kind: ``invalid``, ``signature`` or
    #: ``oversize``.
    refusal: str
    #: When it became owed, and when it was refused.
    owed_at: datetime
    refused_at: datetime


class RefusedEventsPage(BaseModel):
    """One page of the events the bus refused, oldest written first."""

    events: list[RefusedEventSummary]
    #: The ``after`` the next page starts from; ``None`` once this page reached the last.
    next: int | None = None


class RetriedEvent(BaseModel):
    """A refused event asked for again: owed from now, and sent by the relay's next tick the bus takes it on."""

    event_id: str
    state: Literal["owed"] = "owed"


class EndedEvent(BaseModel):
    """A refused event an operator ended: its row is gone, and nothing will send it."""

    event_id: str
    state: Literal["ended"] = "ended"


# --------------------------------------------------------------------------- #
# Deletion protection + recoverable drops (#73 / #75)
# --------------------------------------------------------------------------- #


class SetProtectionRequest(RequestBody):
    """The one field the protection doors write. Setting is idempotent; clearing removes the flag.

    ONE definition for the table, namespace and warehouse doors, so the contract names one schema: a copy per
    endpoint module makes FastAPI qualify each name with its module path
    (``catalog__api__v1__endpoints__tables__SetProtectionRequest``), which every generated client then carries.
    """

    protected: bool


class ProtectionResponse(BaseModel):
    id: str
    protected: bool
    # Who armed it (the OpenFGA user they are, or `anonymous` where no caller was verified), from the record — None on
    # an unprotected object and on the SET response (the caller knows who they are). A refused drop can then NAME the
    # armer (#123).
    set_by: str | None = None


type LabelKind = Literal["marker", "free_text", "enumerated"]
type LabelScope = Literal["namespace", "table"]


class LabelDefinition(BaseModel):
    """One label a project defines."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Minted at the first definition, kept while the name is defined.
    uuid: str
    project: str
    name: str
    description: str | None = None
    #: The object kinds the label may be attached to.
    scope: list[LabelScope] = Field(min_length=1)
    kind: LabelKind
    #: The values an ``enumerated`` label may hold; ``None`` for the other kinds.
    allowed_values: list[str] | None = None
    defined_by: str | None = None
    defined_at: StoredInstant


class LabelDefinitionRequest(RequestBody):
    """A label a project defines, or the definition its name holds, evolved (ADR 0211).

    The name is the label's for good; its scope and its allowed values only grow, and its kind never changes, so a
    label already attached stays valid.
    """

    name: str
    description: str | None = None
    #: The object kinds it may be attached to.
    scope: list[LabelScope]
    #: ``marker`` carries no value, ``free_text`` any value, ``enumerated`` one of ``allowed_values``.
    kind: LabelKind
    allowed_values: list[str] | None = None


class SetLabelRequest(RequestBody):
    """Attach a label the object's project defines, with its value; a marker carries none."""

    name: str
    value: str | None = None


class RemoveLabelRequest(RequestBody):
    """Remove a label from the object."""

    name: str


class ObjectLabelsResponse(BaseModel):
    """The labels a table or namespace carries, each with its value (``None`` for a marker)."""

    kind: LabelScope
    id: str
    uuid: str
    labels: dict[str, str | None]
    #: On a describe, the labels its project defines for its kind, each a ``LabelDefinition``: what its owner may
    #: attach, read by whoever may read the object, whether or not they are a member of the project.
    available: list[LabelDefinition] | None = None


class ContractResponse(BaseModel):
    """The data contract a table holds (ADR 0212): the ODCS v3 document its owner set, or none."""

    table: str
    uuid: str
    #: The ODCS v3 document as it was set; ``None`` for a table holding no contract.
    contract: dict[str, Any] | None = None
    set_by: str | None = None
    set_at: AwareDatetime | None = None


class LabelledObjectsResponse(BaseModel):
    """A page of a project's labelled objects the caller may see, each named as it is named now."""

    project: str
    objects: list[ObjectLabelsResponse]
    page_token: str | None = None


class TrashEntry(BaseModel):
    """One recoverable drop — what the owner needs to decide whether to undrop before the deadline."""

    #: A dropped table or a namespace a recoverable cascade dropped; each has its own undrop door.
    kind: Literal["table", "namespace"]
    #: The name the object held when it was dropped, which the undrop restores it under.
    id: str
    #: The object's uuid: several dropped objects may have held one name, and an undrop names one by it (`?uuid=`).
    uuid: str
    location: str
    dropped_by: str
    dropped_at: StoredInstant
    #: When recovery ends (ADR 0146): past it the undrop is refused, the object's grants are revoked, and its
    #: bytes wait for the purge.
    expires_at: StoredInstant
    #: True once `expires_at` has passed: the drop is final, though its bytes may stand until the purge.
    expired: bool = False


#: What a table's last maintenance pass is told as: a fixed sentence per step, never the failure's own message, which may
#: name a location or a store's answer (`lakehouse.records.maintenance_outcomes`).
_PASS_SUMMARIES: Final[dict[FailedStep | None, str]] = {
    None: "the last maintenance pass completed",
    "open": "maintenance could not open the table",
    "refs": "maintenance could not read the table's tags and branches",
    "maintain": "maintenance failed reclaiming the table's old versions",
    "auto_cleanup": "maintenance could not disarm commit-path cleanup on the table",
    "committed files": "maintenance could not check the files the table's commits added",
    "pass": "the maintenance pass failed before it had passed every dataset of the table",
}


class LastMaintenancePass(BaseModel):
    """The table's last maintenance pass: when it ran and whether it failed. A failure is named by its step and the class
    of what failed it, with a fixed summary; the cause itself is in maintenance's log, for the operator."""

    attempted_at: AwareDatetime
    outcome: Literal["ok", "failed"]
    #: The step that failed; absent after a pass that did not.
    failed_at: FailedStep | None = None
    #: The class of what failed it (``OSError``, ``ValueError``); absent after a pass that did not.
    error_class: str | None = None
    summary: str
    #: How many passes in a row have failed, this one included.
    consecutive_failures: int = Field(ge=0)

    @classmethod
    def of(cls, record: PassOutcomeRecord) -> Self:
        """``record`` as its table's readers are told it."""
        return cls(
            attempted_at=record.attempted_at,
            outcome="ok" if record.ok else "failed",
            failed_at=record.failed_at,
            error_class=record.error_class,
            summary=_PASS_SUMMARIES[record.failed_at],
            consecutive_failures=record.consecutive_failures,
        )


class TableTasks(BaseModel):
    """What is pending or last ran for a table: each recoverable drop under its name its caller may see, and the last
    maintenance pass of the table its name holds now, absent when none ran or the caller may not describe it."""

    trash: list[TrashEntry]
    maintenance: LastMaintenancePass | None = None


class TrashListing(BaseModel):
    """A page of a warehouse's trash: each recoverable drop under it its caller holds a grant on ([[LH-556]])."""

    objects: list[TrashEntry]
    #: Continues the listing; absent once every drop was judged (`lance_docs/ns_catalog/spec.yaml` PageToken).
    page_token: str | None = None


class MeProject(BaseModel):
    """One tenant the caller belongs to, at their strongest role (``admin`` wins over ``member``)."""

    project: str
    role: Literal["admin", "member"]


#: A lookup ``/management/v1/me`` makes of OpenFGA: the two estate verbs, and the projects the caller administers and
#: the ones it is a member of.
type MeLookup = Literal["estate_admin", "can_create_project", "admin_projects", "member_projects"]


class MeResponse(BaseModel):
    """The caller's self-describe: verified claims + effective (possibly degraded) FGA standing."""

    sub: str
    name: str | None
    email: str | None
    estate_admin: bool
    #: Whether ``POST /management/v1/projects`` would admit the caller: the estate admin or an operator (ADR 0143).
    can_create_project: bool
    projects: list[MeProject]
    #: The lookups OpenFGA did not answer within the request's budget, each read as the answer that grants nothing
    #: (``false``, or no project), so a reader tells "you belong to no project" from "could not be read". Empty when every
    #: lookup answered.
    unanswered: list[MeLookup] = Field(default_factory=list)


#: The membership ladder the members API will grant, most privileged first, and the request type that
#: names one rung of it. Here rather than in ``endpoints/members.py`` because ``MemberList`` advertises the ladder
#: on the wire (so a UI does not keep a second copy of the model's rungs) — the endpoint's own policy
#: constants (lock-out protection's ``ADMINISTRATIVE``) stay with the routing logic that enforces them.
type Rung = Literal["admin", "member"]
GRANTABLE: tuple[Rung, ...] = ("admin", "member")


class Member(BaseModel):
    """One direct grant on this tenant."""

    #: The FGA user string as stored (``user:gina``, ``role:<id>#assignee``). Verbatim,
    #: because it is what a revoke must send back and a prettified name that cannot round-trip is a trap.
    user: str
    relation: Rung
    #: ``git`` where the identity that reconciles git's declarations granted the rung and may take it back; ``self``
    #: where it was granted at a door, which that identity's revoke leaves standing (ADR 0235 §8). Required, so a
    #: constructor that forgets the mark fails rather than calling git's grant a door's.
    managed_by: Literal["git", "self"]


class MemberList(BaseModel):
    members: list[Member]
    #: The rungs this API will grant, so a UI does not keep a second copy of the model's ladder.
    grantable: list[Rung] = Field(default_factory=lambda: list(GRANTABLE))


class DeclaredGrant(BaseModel):
    """One rung the declaring identity asked for on an object and has not let go (ADR 0235 §8)."""

    #: A principal key (``dex~carol``) or a userset (``role:<id>#assignee``), as a grant or revoke door takes it.
    grantee: str
    relation: str
    #: Whether the store holds the tuple: ``false`` where the tuple went and the record stayed, as a delete at the raw
    #: tuple door leaves it.
    held: bool
    #: Whether the declaring identity wrote the tuple: ``false`` where it asked for a rung already granted at a door,
    #: which its revoke leaves standing.
    written: bool


class DeclaredGrantList(BaseModel):
    """The rungs the declaring identity asked for on one object, ordered by grantee and relation."""

    grants: list[DeclaredGrant]


class GrantRequest(RequestBody):
    #: A bare subject (``gina``) or a full FGA user string. Normalised by the endpoint — asking a UI to
    #: know the prefix is asking it to know the authorization model.
    user: str = Field(min_length=1, max_length=256)
    relation: Rung


class RoleCreateRequest(RequestBody):
    """A role to mint in a project ([[LH-557]]): its name, unique in the project, and what it is for."""

    name: str = Field(min_length=1, max_length=255, pattern=STORABLE_TEXT)
    description: str | None = Field(default=None, max_length=1024, pattern=STORABLE_TEXT)
    #: `git` declares the role as git's (ADR 0235), which only the identity that reconciles the estate's declaration
    #: may: who is in it and its end are then that identity's alone. A role of that name that stands and git does not
    #: declare is refused 409 and left as it stood, unless `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a role that stands and git does not declare, with whoever is in it. Only with `managed_by: git`.
    adopt: bool = False

    @model_validator(mode="after")
    def _only_a_declared_create_adopts(self) -> Self:
        if self.managed_by is None and self.adopt:
            raise ValueError("`adopt` takes a role over for git, so it is sent only with `managed_by: git`")
        return self


class RoleRecord(BaseModel):
    """A project's role: ``role:<id>`` in OpenFGA is this ``id``."""

    id: UUID
    project: str
    name: str
    description: str | None = None
    created_at: AwareDatetime
    #: The principal that minted it.
    created_by: str
    #: Who owns the role's declaration: `git` (ADR 0235), or `self`, its project's role doors.
    managed_by: Literal["git", "self"] = "self"

    @field_validator("managed_by", mode="before")
    @classmethod
    def _an_unmarked_row_is_its_doors(cls, value: object) -> object:
        return "self" if value is None else value


class Role(RoleRecord):
    """A role and its direct assignees, each the FGA user string a revoke sends back (``user:<principal>``, or
    ``role:<id>#assignee`` for a nested role). The assignees are left out of a listing."""

    assignees: list[str] | None = None


class RoleList(BaseModel):
    roles: list[Role]


class AssigneeRequest(RequestBody):
    """One assignee of a role: a principal (``dex~gina``), its ``user:`` id, or another role of the same project
    (``role:<id>#assignee``)."""

    user: str = Field(min_length=1, max_length=256)


class RoleDeleted(BaseModel):
    """What one delete of a role did: the role, and how many tuples on it and naming it went with it."""

    role: RoleRecord
    tuples_revoked: int


# --------------------------------------------------------------------------- #
# Control events (`/management/v1/events`)
# --------------------------------------------------------------------------- #


class EventsResponse(BaseModel):
    """A poll response: control events strictly after the caller's cursor, read off the control stream, the cursor after
    them (the stream's sequence, the same on every replica), and a reset flag (``True`` when the stream no longer holds
    what came after the caller's cursor → the console should re-read all)."""

    events: list[CatalogControlEvent]
    cursor: int
    reset: bool


class CommitEvent(BaseModel):
    """One announcement the commit topic holds: its sequence on the stream, and the CloudEvents envelope as it was published,
    the OpenLineage event its producer signed as its ``data``."""

    seq: int
    event: dict[str, Any]


class CommitEvents(BaseModel):
    """A page of the commit feed: the announcements after the caller's cursor that it may see, the cursor after the last
    message read (served or not, so a page that served nothing still moves it), and a reset flag (``True`` when the stream
    no longer holds what came after the caller's cursor: retention removed it, or the stream was made again)."""

    events: list[CommitEvent]
    cursor: int
    reset: bool


# --------------------------------------------------------------------------- #
# Warehouse registry reads + deletion (`/management/v1/warehouses`)
# --------------------------------------------------------------------------- #


class DeleteWarehouseResponse(BaseModel):
    """What the delete ACTUALLY did — reported step by step, never assumed.

    A warehouse delete touches four independent stores (the native namespaces, OpenFGA, the registry, the
    bucket) and only three of them run by default. Reporting each separately is what makes a partial
    failure diagnosable instead of a lie: ``bucket_purged=false`` names bytes that are still there, and
    ``tuples_revoked`` is a count OpenFGA really returned.
    """

    id: str
    #: The bucket the warehouse owned — named even when it was NOT purged, so the operator knows what survived.
    bucket: str
    #: Every namespace a ``cascade`` actually dropped, nested ones included, in the order it dropped them (empty on a
    #: non-cascade delete).
    namespaces_dropped: list[str]
    #: Every table a ``cascade`` detached itself, by name, in the order it detached them, a table no uuid identified
    #: among them (empty on a non-cascade delete). A table the warehouse's trash held is ended, not detached, and not here.
    tables_removed: list[str]
    #: Tuples removed across the warehouse object AND every namespace and table a cascade removed under it, those a
    #: recoverable drop kept included. 0 when FGA is off.
    tuples_revoked: int
    bucket_purged: bool
    objects_purged: int


# --------------------------------------------------------------------------- #
# Tenants (`/management/v1/projects`)
# --------------------------------------------------------------------------- #


class ProjectWarehouse(BaseModel):
    """One warehouse of the project: what an estate observer needs at a glance."""

    id: str
    bucket: str
    status: WarehouseStatus


class ProjectResponse(BaseModel):
    """A tenant: its name, the warehouses that stand in it, its effective FGA admins (``[]`` when FGA is off, and
    ``[]`` with ``admins_unanswered`` when OpenFGA did not answer: degraded, never fabricated), and its deletion
    protection."""

    project: str
    warehouses: list[ProjectWarehouse]
    admins: list[str]
    #: Whether OpenFGA did not answer who administers the project, so ``admins`` is empty for want of an answer and
    #: says nothing about who administers it.
    admins_unanswered: bool = False
    #: Whether the project's delete is refused without `force=true` ([[LH-549]]), set and cleared through
    #: `POST /management/v1/projects/{project_id}/protection`.
    protected: bool = False
    #: Who armed the protection (the OpenFGA user they are, `system:declaration`, or `anonymous` where no caller was
    #: verified); None while the project is unprotected.
    protected_by: str | None = None
    #: `git` while git declares the project ([[XC-213]]): its doors then refuse a change to its protection and its
    #: delete, which the declaration owns. `self` for a project its own doors manage.
    managed_by: Literal["git", "self"] = "self"


class ProjectListing(BaseModel):
    """A page of the projects the caller may see, and the token that resumes the listing after it; no token once the
    listing is done."""

    projects: list[ProjectResponse]
    page_token: str | None = None


class CreateProjectRequest(RequestBody):
    """The create payload: the tenant's id, and who administers it when a machine creates it."""

    id: str
    #: The person seeded as the project's admin. Required when the caller is a machine identity, which
    #: never becomes a tenant's admin itself (LH-433); refused from a person, who is the admin, and from a create that
    #: declares the project as git's, whose admins are grants git declares.
    admin: str | None = None
    #: `git` declares the project as git's (ADR 0235), which only the identity that reconciles the estate's declaration
    #: may: its doors then admit that identity alone. A project that stands and git does not declare is refused 409 and
    #: left as it stood, unless `adopt` is set.
    managed_by: Literal["git"] | None = None
    #: Take over a project that stands and git does not declare, as it stands. Only with `managed_by: git`.
    adopt: bool = False

    @model_validator(mode="after")
    def _a_declared_create_names_no_admin_and_only_it_adopts(self) -> Self:
        if self.managed_by is None and self.adopt:
            raise ValueError("`adopt` takes a project over for git, so it is sent only with `managed_by: git`")
        if self.managed_by is not None and self.admin is not None:
            raise ValueError("a project git declares names no `admin`: its admins are the grants git declares on it")
        return self


class DeleteProjectResponse(BaseModel):
    """What the delete actually removed: the retired tenant and how many FGA tuples went with it.

    The count is reported rather than assumed — an operator retiring a tenant needs to see that the authz
    side really happened (``0`` on an FGA-off stack is a fact, not a silent success)."""

    project: str
    tuples_revoked: int


#: The three questions a consumer can ask of a version window.
#:
#: `deleted` IS NOT LIKE THE OTHER TWO, and the asymmetry is the whole reason it is called out here.
#: The version columns describe rows the table STILL HAS, so `inserted` and `updated` are scan
#: predicates over them — while a deleted row is gone from the scan entirely and no predicate can name
#: it. Lance answers that question from the TRANSACTION range instead
#: (`DatasetDelta.get_deleted_row_ids()`, which streams a single `_rowid` column), so the door branches
#: on the kind rather than composing one filter for all three.
type ChangeKind = Literal["inserted", "updated", "deleted"]


class TableChangesRequest(RequestBody):
    """What a consumer asks for when following a table (§ J4).

    NOT a spec model — the Lance Namespace spec has no change-feed op — so it is declared here rather
    than imported. That makes this a NON-SPEC route on a spec-conformant surface, which § B2 is already
    carving out (25 route groups); this is a deliberate 26th, placed with `query`/`count_rows`/`blobs`
    because a change feed is a DATA-PLANE read, not a management operation. When B2 carves, it moves
    with the data doors, not with the admin ones.
    """

    begin_version: int
    end_version: int | None = None
    kind: ChangeKind = "inserted"
    columns: list[str] | None = None
    #: Honoured like every other read door's: a branch-scoped feed that answered from main would report
    #: changes for a dataset the caller did not ask about — the defect `count_rows` already paid for.
    branch: str | None = None
