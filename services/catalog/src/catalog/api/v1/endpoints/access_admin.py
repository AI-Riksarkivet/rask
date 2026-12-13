"""Estate-admin FGA administration API (``/management/v1/access``): raw tuples, the model text, and a check.

The RAW-tuple counterpart of the per-object ``…/access/*`` surfaces (#51/#68/#72/#81): where those answer
questions about ONE table/namespace at the owner bar, this browses and edits the authorization store
itself — every tuple, any type — so it is gated on the estate root: the surface is estate-wide,
therefore observing (or mutating) it is a PLATFORM privilege, ``can_administer_authz`` on the fixed root
object (``settings.fga_root_object``), decided explicitly per handler because ``/management/v1/access`` matches no
resource prefix in ``route_guard.authorize`` (the router gate only sets the 401/503 floor).

Fail-closed and model-true throughout: FGA off → 406 Unsupported (nothing to administer), an unwired client → 503,
and every relation/type named by a caller is validated against the COMPILED model first, so a phantom
relation or a non-assignable (derived ``can_*``) tuple write is a clean 400 here — never an OpenFGA 400
that fails closed to a 503, and never a write the idempotent-duplicate handling could swallow as success.
Tuple writes/deletes are additionally audited (``access_tuple_write`` / ``access_tuple_delete``, the
``access_grant`` pattern) on top of the gate's allow/deny record; reads audit the disclosure
(``access_tuples_read``), mirroring ``access_review``.
"""

import logging
import uuid
from functools import lru_cache, partial
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    InvalidInputError,
    NamespaceNotFoundError,
    PermissionDeniedError,
    ServiceUnavailableError,
    TableNotFoundError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict

from catalog.api import announcing
from catalog.api.announcing import Announcer, AnnouncerDep
from catalog.api.authz import decisions, door_gates, userset_members
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, FgaClientDep, Resolver, ResolverDep, SettingsDep
from catalog.api.security import Caller, CurrentToken, actor_of
from catalog.core.config import CatalogStore, Settings
from catalog.core.identifiers import is_spelled_as_a_uuid, parse_identifier
from catalog.core.not_found import PrincipalRecordNotFoundError
from catalog.schemas import (
    AccessCheckBody,
    AccessCheckResult,
    AccessExpandNode,
    AccessExpandRequest,
    AccessExpandResponse,
    AccessListObjectsRequest,
    AccessListObjectsResponse,
    AccessListUsersRequest,
    AccessListUsersResponse,
    AccessModelResponse,
    AccessSimulateRequest,
    AccessSimulateResult,
    AccessTuple,
    AccessTuplesPage,
    NamedAccessTuple,
    PrincipalDeleted,
    PrincipalRecord,
    TupleCondition,
)
from catalog.services import declaration, object_names, principals, roles, subject_tuples
from catalog.services.announcement_intents import Announcement, ControlMessage, PrincipalRecorded
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.principal import is_principal
from lakehouse.governed.settings import FgaSettings


log = logging.getLogger(__name__)


#: OpenFGA's Read page-size ceiling — a larger request is a server-side 400, so cap it at the API edge.
_MAX_PAGE_SIZE = fga_reads.READ_PAGE_SIZE
#: The warehouse relation only the catalog's own maintainer seed and its declaration converge write ([[LH-473]]).
_MAINTENANCE = "maintenance"


@lru_cache
def _model_types() -> frozenset[str]:
    """Every type the compiled model defines — an object naming any other type is a clean 400."""
    return frozenset(td["type"] for td in fga_model.load_model()["type_definitions"])


@lru_cache
def _defined_relations(fga_type: str) -> frozenset[str]:
    """Every relation the compiled model defines on ``fga_type`` (base rungs, ``can_*`` actions, and the
    structural edges) — what a CHECK may probe. Read from ``model.json`` (what the app loads) so a phantom
    relation can never reach OpenFGA as a 400 that fails closed to a 503."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            return frozenset(td.get("relations") or {})
    return frozenset()


@lru_cache
def _assignable_relations(fga_type: str) -> frozenset[str]:
    """The relations on ``fga_type`` that accept a DIRECT tuple (non-empty ``directly_related_user_types``
    in the model metadata) — what a tuple WRITE/DELETE may name. A derived ``can_*`` action is defined but
    not assignable: OpenFGA rejects such a write with the same 400 class the idempotent-duplicate handling
    swallows, so without this pre-check a no-op write could report 200."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            meta = (td.get("metadata") or {}).get("relations") or {}
            return frozenset(r for r, m in meta.items() if m.get("directly_related_user_types"))
    return frozenset()


@lru_cache
def _model_dsl() -> str:
    """The checked-in ``model.fga`` DSL text, read ONCE per process (catalog-api-18).

    ``fga_model.load_model_dsl()`` is an uncached blocking ``Path.read_text()`` of a file BAKED INTO THE
    IMAGE — it cannot change while the process runs, so re-reading it per request bought nothing and
    cost a filesystem round trip inside an ``async def``. Cached here alongside ``_model_types`` /
    ``_model_conditions``, which already read the compiled twin exactly this way. The route still hands
    the first (cold) call to a threadpool, so even the read that does happen never blocks the loop.
    """
    return fga_model.load_model_dsl()


@lru_cache
def _model_conditions() -> dict[str, dict[str, str]]:
    """``{condition: {parameter: type}}`` from the compiled model, types stripped to their short form
    (``TYPE_NAME_TIMESTAMP`` → ``timestamp``).

    Read from the model rather than hand-listed for the usual reason — a UI offering a parameter the
    condition does not take, or missing one it requires, produces an OpenFGA 400 that this API's
    fail-closed handling turns into a 503 for everyone.
    """
    out: dict[str, dict[str, str]] = {}
    for name, spec in (fga_model.load_model().get("conditions") or {}).items():
        params = (spec or {}).get("parameters") or {}
        out[name] = {p: str(v.get("type_name", "")).removeprefix("TYPE_NAME_").lower() for p, v in params.items()}
    return out


@lru_cache
def _conditions_for(fga_type: str, relation: str) -> frozenset[str]:
    """The conditions this relation may be granted WITH on this type.

    A rung accepts both forms in this model (`[user, …, user with non_expired_grant, …]`), so an empty
    set here means the rung is permanent-only — and a caller naming a condition on it is a clean 400
    rather than an OpenFGA rejection that fails closed to 503."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] != fga_type:
            continue
        meta = ((td.get("metadata") or {}).get("relations") or {}).get(relation) or {}
        return frozenset(t["condition"] for t in meta.get("directly_related_user_types") or [] if t.get("condition"))
    return frozenset()


def _validated_object(obj: str) -> str:
    """Require ``<type>:<id>`` with a model-defined type and a non-empty id."""
    obj_type, sep, obj_id = obj.partition(":")
    if not sep or not obj_id:
        raise InvalidInputError(f"object must be '<type>:<id>', got {obj!r}")
    if obj_type not in _model_types():
        raise InvalidInputError(f"{obj_type!r} is not a type the authorization model defines")
    return obj


#: The types whose objects OpenFGA holds by the uuid the catalog minted and the catalog's doors address by name, each with
#: the spec's error for a name no object holds (`lance_docs/ns_catalog/namespace/operations/errors.md`: codes 4 and 1).
_NOT_FOUND: Final[frozendict[str, type[TableNotFoundError | NamespaceNotFoundError]]] = frozendict(
    {"table": TableNotFoundError, "namespace": NamespaceNotFoundError}
)


async def _held_object(resolver: Resolver, obj: str) -> str:
    """The object a caller named, as OpenFGA holds it ([[LH-591]]).

    A table or namespace is held by its uuid (``table:<uuid>``, [[LH-524]]), so an id spelled as a uuid is that object,
    and any other id is a name, resolved through the request's :class:`Resolver` as every door resolves one. A
    uuid-spelled id is never read as a name first: a namespace named after another object's uuid would then stand in
    for that object in the estate admin's question. Every other type's object is held as written.

    Raises:
        InvalidInputError: The object is not ``<type>:<id>`` of a type the model defines, or names a warehouse as a namespace.
        TableNotFoundError: No table has the name.
        NamespaceNotFoundError: No namespace has the name.
        UnidentifiedObjectError: The object the name resolves to records no uuid.
    """
    obj_type, _, obj_id = _validated_object(obj).partition(":")
    if obj_type not in _NOT_FOUND:
        return obj
    if is_spelled_as_a_uuid(obj_id):
        return f"{obj_type}:{obj_id.lower()}"
    segments = parse_identifier(obj_id)
    # A one-segment namespace name is a warehouse ([[LH-593]]), which this door is asked about under its own type:
    # answered here it would report on `warehouse:<id>` under a namespace's name, registered or not.
    if obj_type == "namespace" and len(segments) == 1:
        raise InvalidInputError(f"'{obj_id}' names a warehouse, not a namespace: ask about warehouse:{obj_id}")
    held = await resolver.object(obj_type, segments)
    if held is None:
        raise _NOT_FOUND[obj_type](f"{obj_type} not found: {obj_id}")
    return held


async def _named(resolver: Resolver, settings: CatalogStore, obj: str, *, database: Database) -> tuple[str, str | None]:
    """The object a caller named as OpenFGA holds it (:func:`_held_object`), and the name it holds now, so an answer reads
    the same whichever form the caller asked in.

    A name the request's :class:`Resolver` just resolved is the name the object holds; only an object named by its uuid
    is looked up (:func:`object_names.current_names`), which reads every root's index, each root a warehouse ``database``
    holds.
    """
    held = await _held_object(resolver, obj)
    obj_type, _, obj_id = obj.partition(":")
    if obj_type not in _NOT_FOUND:
        return held, None
    if not is_spelled_as_a_uuid(obj_id):
        return held, fga_ids.canonical_object_id(parse_identifier(obj_id))
    roots = await object_names.index_roots(database, settings)
    names = await run_in_threadpool(partial(object_names.current_names, settings, database, [held], roots=roots))
    return held, names.get(held)


def _qualified_subject(user: str) -> str:
    """Resolve to a FULL subject (`fga_ids.grantee_object`): a subject is the user it is; a qualified object or userset
    (``role:<id>#assignee``) passes through verbatim — the same resolution as the
    per-object access/check + access/grant surfaces (double-prefixing would falsely deny every check)."""
    return fga_ids.grantee_object(user)


def _tuple_user(user: str, *, evaluated: bool) -> str:
    """The user a caller-named tuple names: a principal, as :func:`_qualified_subject` resolves it, with one exception.

    A delete names a stored ``user:<id>`` that is no principal exactly as the store holds it (a raw IdP subject the
    store already held, [[LH-063]]). A delete only removes access, and refusing it would leave such a grant irrevocable
    through the body the Inspector sends back, as :func:`_validated_write_tuple` keeps a clock-pinned grant revocable.
    A write, a bare value and a stored id that is a principal are resolved as before, so a revoke never misses the
    encoded tuple it names.
    """
    kind, typed, stored = user.partition(":")
    if not evaluated and typed and kind == "user" and not is_principal(fga_ids.subject_of(stored)):
        return user
    return _qualified_subject(user)


async def _require_fga_client(client: FgaClientDep) -> OpenFgaClient:
    """The wired client, or the same 503 the gate raises.

    Duplicated with `estate_gate` deliberately and minimally: FastAPI resolves dependencies
    independently, so this cannot read the gate's result. Both go through the SAME body
    (`decisions.require_wired`), the gate runs first, so the refusal here is unreachable in practice —
    it exists so the TYPE is honest.
    """
    return decisions.require_wired(client)


#: The raw OpenFGA client, for the handlers that operate on the tuple store directly.
#:
#: SEPARATE FROM THE GATE on purpose. `estate_gate` used to return this, so authorization and injection
#: were one call and every handler had to make it. Splitting them lets the gate live on the router —
#: where a new route inherits it — while a handler that needs the client says so in its own signature.
#:
#: Non-optional: `estate_gate` has already refused an unwired client with a 503 before any handler runs,
#: so `None` is unreachable here and typing it optional would push a check into nine places that the
#: door has already made once.
EstateFgaClient = Annotated[OpenFgaClient, Depends(_require_fga_client)]


async def estate_gate(context: AuthzContextDep) -> None:
    """The estate-admin door every ``/management/v1/access`` route clears (mirrors ``/management/v1/events``).

    ON THE ROUTER, not called nine times by hand. This used to be `_estate_gate`, opened explicitly at
    the top of all nine handlers — every one of them correct, which is exactly the hazard: the tenth
    route is the one that forgets, and nothing would have said so. `authn.md` gives the rule directly —
    "apply at the router level when every route in the group needs the same check — cheaper to read and
    harder to forget" — and this is the estate's highest-privilege router, reading and WRITING the raw
    tuple store that is the authorization state of everything.

    It returns None now rather than the client. Handlers that need the client object take `FgaClientDep`
    instead, so the gate does one job and the injection does the other.

    FGA off → 406 Unsupported (there is no store to administer, unlike the events feed which still serves its buffer);
    enabled-but-unwired → 503 fail-closed; then ``can_administer_authz`` on the fixed root object — a
    platform privilege, NOT per-project, because the tuple store is the whole estate's authorization state
    (authz scope == data scope, the #12 events fix). The gate itself audits the allow/deny.
    """
    decisions.require_fga(context.settings, context.client, feature="FGA administration")
    await door_gates.require_relation(context, relation="can_administer_authz", obj=context.settings.fga_root_object)


#: ONE DOOR for the whole router. See `estate_gate` — this replaces nine hand-written calls, and is
#: declared here rather than at the top of the file only because it must follow the function it names.
management_router = APIRouter(prefix="/management/v1/access", tags=["access"], dependencies=[Depends(estate_gate)])


@management_router.get("/tuples")
async def read_access_tuples(
    *,
    client: EstateFgaClient,
    resolver: ResolverDep,
    settings: SettingsDep,
    database: DatabaseDep,
    token: CurrentToken,
    object_type: Annotated[str | None, Query(description="with user=, that subject's tuples on the objects of this type (e.g. 'table')")] = None,
    user: Annotated[str | None, Query(description="filter by subject (bare id = user:<id>)")] = None,
    object: Annotated[str | None, Query(description="filter by one full object ('table:<uuid>', as OpenFGA holds a table)")] = None,
    page_size: Annotated[int | None, Query(ge=1, le=_MAX_PAGE_SIZE)] = None,
    continuation: Annotated[str | None, Query(description="the previous page's continuation token")] = None,
) -> AccessTuplesPage:
    """One page of the raw tuple store, estate-admin gated.

    Each filter is one OpenFGA's Read answers: ``object`` alone (one object's tuples), ``user`` with ``object`` or
    ``object_type`` (that subject's tuples on the object, or on the objects of the type), or no filter (the whole store,
    paginated). Read refuses a filter naming no object type, and one naming a type with neither an object id nor a user
    (OpenFGA v1.18.3), and OpenFGA's refusal would reach the caller as a 503, so ``user`` alone and ``object_type`` alone
    are a 400 here, naming the half to add. Each table and namespace object is answered with the name it holds now
    (``name``, [[LH-591]]), and an ``object`` filter may name a table or namespace by its name or its uuid.
    """
    if object is not None:
        obj_filter: str | None = await _held_object(resolver, object)
    elif object_type is not None:
        if object_type not in _model_types():
            raise InvalidInputError(f"{object_type!r} is not a type the authorization model defines")
        if user is None:
            raise InvalidInputError(
                "a type-only filter is not supported: OpenFGA's Read API needs an object id or a user beside an "
                "object type — add user= (that subject's tuples of this type) or object= (one object's tuples)"
            )
        obj_filter = f"{object_type}:"
    elif user is not None:
        raise InvalidInputError(
            "a user-only filter is not supported: OpenFGA's Read API requires an object type whenever a "
            "tuple filter is sent — add object_type= (that subject's tuples of one type) or object= (one object's tuples)"
        )
    else:
        obj_filter = None  # no filter at all → the whole store, paginated
    subject = caller_subject(token)
    resource = obj_filter or "*"
    try:
        tuples, next_token = await fga_reads.read_tuples(
            client,
            user=_qualified_subject(user) if user else None,
            obj=obj_filter,
            page_size=page_size,
            continuation_token=continuation,
        )
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_TUPLES_READ, AuditOutcome.FAILURE, subject=subject, resource=resource, reason="authz_unavailable")
        raise
    # #41: the raw-tuple listing is an estate-wide ACL disclosure — audit it distinctly from the gate's
    # allow, exactly like access_review on the per-object surface.
    audit(AuditAction.ACCESS_TUPLES_READ, AuditOutcome.SUCCESS, subject=subject, resource=resource, delivered=len(tuples))
    roots = await object_names.index_roots(database, settings)
    names = await run_in_threadpool(partial(object_names.current_names, settings, database, [t.object for t in tuples], roots=roots))
    return AccessTuplesPage(
        tuples=[_as_access_tuple(t, name=names.get(t.object)) for t in tuples],
        continuation=next_token,
    )


def _as_access_tuple(t: fga_writes.ClientTuple, *, name: str | None = None) -> NamedAccessTuple:
    """Map a stored tuple out to the wire, CONDITION INCLUDED.

    Dropping the condition here would make every time-boxed grant read back as permanent — the UI
    would show no expiry, and a reviewer auditing "who has writer on bronze" would see a name that is
    in fact about to lapse (or has already). The distinction is the entire feature."""
    condition = None
    if (c := getattr(t, "condition", None)) is not None and getattr(c, "name", None):
        condition = TupleCondition(name=c.name, context=dict(getattr(c, "context", None) or {}))
    return NamedAccessTuple(user=t.user, relation=t.relation, object=t.object, condition=condition, name=name)


def _validated_write_tuple(body: AccessTuple, *, evaluated: bool) -> fga_writes.ClientTuple:
    """Validate a caller-named tuple against the compiled model before it can reach OpenFGA.

    ``evaluated`` is True when OpenFGA will evaluate the tuple (a write, a simulated hypothesis) and False
    for a delete, which OpenFGA resolves by key alone. Only an evaluated tuple is refused the check's
    clock: the read door echoes a stored condition verbatim, so a delete refusing it would leave a
    clock-pinned grant irrevocable through the body the Inspector sends back. The refusal is
    ``fga_reads.reject_stored_clock``, which ``fga_writes.write_tuples`` and ``fga_reads.check`` also run; calling it here
    answers before a simulation's baseline check has been sent.
    """
    obj = _validated_object(body.object)
    fga_type = obj.partition(":")[0]
    assignable = _assignable_relations(fga_type)
    if body.relation not in assignable:
        raise InvalidInputError(f"{body.relation!r} is not a directly-assignable relation on {fga_type} (one of {', '.join(sorted(assignable))})")

    condition = None
    if body.condition is not None:
        allowed = _conditions_for(fga_type, body.relation)
        if body.condition.name not in allowed:
            detail = f"one of {', '.join(sorted(allowed))}" if allowed else f"{fga_type}#{body.relation} accepts no condition"
            raise InvalidInputError(f"{body.condition.name!r} is not a condition on {fga_type}#{body.relation} ({detail})")
        # Every declared parameter must be supplied. A CEL expression missing an operand does not
        # evaluate to false — it ERRORS, which OpenFGA returns as a 400 and this API fails closed to a
        # 503. Catching it here makes an incomplete grant a clean rejection at the moment it is written,
        # rather than an outage the first time anyone checks the object.
        declared = _model_conditions().get(body.condition.name, {})
        supplied = set(body.condition.context or {})
        required = set(declared) - {fga_reads.CLOCK_PARAMETER}
        if missing := required - supplied:
            raise InvalidInputError(f"condition {body.condition.name!r} needs {', '.join(sorted(missing))}")
        if unknown := supplied - set(declared):
            raise InvalidInputError(f"condition {body.condition.name!r} has no parameter {', '.join(sorted(unknown))}")
        condition = fga_writes.RelationshipCondition(name=body.condition.name, context=dict(body.condition.context or {}))

    tup = fga_writes.ClientTuple(user=_tuple_user(body.user, evaluated=evaluated), relation=body.relation, object=obj, condition=condition)
    if evaluated:
        fga_reads.reject_stored_clock([tup])
    return tup


class _TupleChange(BaseModel):
    """What a raw-tuple door does to the store, and how it audits and announces it."""

    model_config = ConfigDict(frozen=True)

    #: Whether OpenFGA evaluates the tuple (:func:`_validated_write_tuple`): a write does, a delete is resolved by key.
    evaluated: bool
    event: AuditAction
    action: Literal["grant_added", "grant_revoked"]
    door: str


_WRITE = _TupleChange(evaluated=True, event=AuditAction.ACCESS_TUPLE_WRITE, action="grant_added", door="access_tuple_write")
_DELETE = _TupleChange(evaluated=False, event=AuditAction.ACCESS_TUPLE_DELETE, action="grant_revoked", door="access_tuple_delete")


async def _change_tuple(
    client: OpenFgaClient, announcer: Announcer, token: Caller | None, *, body: AccessTuple, change: _TupleChange, store: fga_writes.TupleStore
) -> AccessTuple:
    tup = _validated_write_tuple(body, evaluated=change.evaluated)
    actor = caller_subject(token)
    # The control-plane feed documents that GRANTS tick the cursor — and the per-object grant surface
    # emits, so a raw-tuple write that stayed silent made this the one grant path live surfaces could
    # not see. Filed before the store mutation and sent after it, like access.py ([[LH-576]]).
    condition = getattr(tup, "condition", None)
    told = announcing.grant_announcement(
        tup,
        action=change.action,
        actor=actor_of(token),
        extra={"condition": condition.name} if condition is not None else None,
    )
    async with announcer.announcing(door=change.door, target=tup.object, announcements=[told]) as filing:
        try:
            await store(client, [tup], actor=actor, origin="admin_api")
        except ServiceUnavailableError:
            # Only the FAILURE row is emitted here. The SUCCESS row now comes from inside
            # `fga_writes.write_tuples`/`delete_tuples`, so every write site gets one — and emitting it here too
            # would give this one surface two rows per write while the other six still had none.
            audit(change.event, AuditOutcome.FAILURE, subject=actor, resource=tup.object, grantee=tup.user, relation=tup.relation)
            raise
        await filing.send(told)
    return _as_access_tuple(tup)


#: The estate role git alone names: the declaring identity's, which passes the lock on what git declares (ADR 0235).
_NAMED_BY_GIT: Final = declaration.DECLARING_ROLE


def _refuse_the_role_git_names(body: AccessTuple, settings: FgaSettings, token: Caller | None) -> None:
    """Refuse a write of the declaring identity's role, audited as a denial: its holder passes the lock on everything git
    declares, so the estate's declaration names it and the catalog's converge writes it, and takes back each holder git
    does not name.

    Raises:
        PermissionDeniedError: The tuple names that role on the estate root.
    """
    if (body.relation, body.object) == (_NAMED_BY_GIT, settings.fga_root_object):
        _audit_refusal(body, token, reason="managed_by_git")
        raise PermissionDeniedError(f"{_NAMED_BY_GIT!r} on {settings.fga_root_object} is named by the estate's declaration in git, not written at a door")


def _audit_refusal(body: AccessTuple, token: Caller | None, *, reason: str) -> None:
    """The denial row of a raw tuple door's refusal after the estate gate allowed its caller, so the audit trail shows
    the request refused, as it shows every other refusal of a door's policy."""
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject=caller_subject(token), resource=body.object, grantee=body.user, relation=body.relation, reason=reason)


#: The store's bookkeeping, written and read by the catalog alone: the record of each tuple migration the store has run,
#: and a project's admin revision, which every change of its administration moves (`project_admins`).
_BOOKKEEPING: Final = fga_reads.BOOKKEEPING_RELATIONS


def _refuse_bookkeeping(body: AccessTuple, token: Caller | None) -> None:
    """Refuse a write or a delete of the store's bookkeeping, audited as a denial: a record written here would skip a
    tuple migration on this store, one deleted would run it again, and an admin revision moved here would refuse the next
    change of the project's administration.

    Raises:
        PermissionDeniedError: The tuple names a bookkeeping relation.
    """
    if body.relation in _BOOKKEEPING:
        _audit_refusal(body, token, reason="catalog_bookkeeping")
        raise PermissionDeniedError(f"{body.relation!r} is the catalog's bookkeeping, not written or deleted at a door")


@management_router.post("/tuples")
async def write_access_tuple(
    *, client: EstateFgaClient, announcer: AnnouncerDep, resolver: ResolverDep, settings: SettingsDep, token: CurrentToken, body: AccessTuple
) -> AccessTuple:
    """Write ONE raw tuple (idempotent — a duplicate write is success), echoing the tuple as stored.

    Only a directly-assignable relation the compiled model defines on the object's type is accepted (a
    derived ``can_*`` action or an unknown type/relation is a 400) — the raw-tuple analog of the
    per-object grant surface's grantable-rung guard, without its table/namespace restriction. A table or namespace
    named by its name is written on its uuid object (:func:`_held_object`), the one every decision reads. The
    declaring identity's role is git's to name and is refused here (:func:`_refuse_the_role_git_names`), and so is the
    catalog's own bookkeeping, ``tuple_migration`` and ``admin_revision`` (403, :func:`_refuse_bookkeeping`).
    """
    _refuse_the_role_git_names(body, settings, token)
    _refuse_bookkeeping(body, token)
    fga_ids.require_a_named_issuer(_qualified_subject(body.user), settings.named_idp_ids)
    held = body.model_copy(update={"object": await _held_object(resolver, body.object)})
    return await _change_tuple(client, announcer, token, body=held, change=_WRITE, store=fga_writes.write_tuples)  # noqa: TID251


@management_router.delete("/tuples")
async def delete_access_tuple(
    *, client: EstateFgaClient, announcer: AnnouncerDep, resolver: ResolverDep, token: CurrentToken, body: NamedAccessTuple
) -> AccessTuple:
    """Delete ONE raw tuple (idempotent — an already-absent tuple is success), echoing the tuple removed.

    A table or namespace named by its name is resolved as the write door resolves it (:func:`_held_object`), so a
    revoke sent with the body its grant was written with removes that grant. The body may be a tuple exactly as the
    tuple browser answered it: its ``name`` is the browser's display of the object and is never read, since the object
    decides what is revoked. The catalog's own bookkeeping, ``tuple_migration`` and ``admin_revision``, is refused
    (403, :func:`_refuse_bookkeeping`).
    """
    _refuse_bookkeeping(body, token)
    held = AccessTuple(user=body.user, relation=body.relation, object=await _held_object(resolver, body.object), condition=body.condition)
    return await _change_tuple(client, announcer, token, body=held, change=_DELETE, store=fga_writes.delete_tuples)  # noqa: TID251


@management_router.get("/model")
async def get_access_model(client: EstateFgaClient) -> AccessModelResponse:
    """The authorization model: the checked-in ``model.fga`` DSL text plus the id of the model this catalog checks against.

    Read-only and estate-admin gated: the model reveals the whole privilege topology (which rungs derive
    which actions), the same platform-tier disclosure as the tuple listing.
    """
    model_id = client.get_authorization_model_id() or ""
    return AccessModelResponse(
        # OFF THE LOOP: the first call still touches the filesystem, and this route is `async def`.
        dsl=await run_in_threadpool(_model_dsl),
        authorization_model_id=model_id,
        conditions={name: dict(params) for name, params in _model_conditions().items()},
    )


@management_router.post("/check")
async def check_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessCheckBody
) -> AccessCheckResult:
    """One ``(user, relation, object)`` OpenFGA Check over ANY model type — the estate-wide extension of
    the per-object ``…/access/check`` playground (#68), which stays as-is for table/namespace owners.

    Any relation the compiled model defines on the type may be probed (base rungs included — an admin
    debugging a cascade asks about ``writer``, not just ``can_write_data``); an unknown one is a clean 400.
    ``checked`` echoes the resolved tuple so the verdict is unambiguous: a table or namespace may be named by its name or
    its uuid, and ``checked`` names the uuid object asked about with its name beside it ([[LH-591]]). A userset subject is
    asked as one member of it holding nothing else (``userset_members``), the subject every door checks.

    ``context`` supplies the runtime values a CONDITION needs — ``current_time`` for the model's
    ``non_expired_grant``. An omitted ``current_time`` defaults to the server's now; an explicit one
    wins, which is how a caller asks "was this true at 14:00?".
    """
    fga_type = _validated_object(body.object).partition(":")[0]
    if body.relation not in _defined_relations(fga_type):
        raise InvalidInputError(f"{body.relation!r} is not a relation the model defines on {fga_type}")
    obj, name = await _named(resolver, settings, body.object, database=database)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    subject = caller_subject(token)
    try:
        allowed = await fga_reads.check_fga_user(
            client, fga_user=asked, relation=body.relation, obj=obj, contextual_tuples=membership, context=body.context or None
        )
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_SIMULATE, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    # Same disclosure event as the per-object simulator — one queryable stream for "who probed the graph".
    audit(AuditAction.ACCESS_SIMULATE, AuditOutcome.SUCCESS, subject=subject, resource=obj)
    checked = NamedAccessTuple(user=user, relation=body.relation, object=obj, name=name)
    return AccessCheckResult(allowed=allowed, checked=checked)


def _validated_relation(obj_or_type: str, relation: str) -> str:
    """Require ``relation`` to be one the compiled model defines on the type (base rungs included)."""
    fga_type = obj_or_type.partition(":")[0]
    if relation not in _defined_relations(fga_type):
        raise InvalidInputError(f"{relation!r} is not a relation the model defines on {fga_type}")
    return relation


@management_router.post("/list-objects")
async def list_access_objects(
    *, client: EstateFgaClient, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessListObjectsRequest
) -> AccessListObjectsResponse:
    """ "What can this subject reach?" — every ``type`` object on which ``user`` holds ``relation``.

    The forward half of a who-reaches-what view, and the answer ``GET /tuples`` structurally cannot give: Read needs
    an object type per call and returns only STORED tuples, so enumerating a subject meant one audited
    read per model type and still missed everything derived. ListObjects expands the model, so a table
    reached through role → project → warehouse → namespace shows up here and nowhere else.

    The subject may be a userset (``role:<id>#assignee``), which matters because a grant to a role reaches
    data through the role. It is asked as one member of it holding nothing else (``userset_members``), the subject
    every door checks. ``names`` gives each table's and namespace's name
    now beside its uuid object ([[LH-591]]).
    """
    if body.type not in _model_types():
        raise InvalidInputError(f"{body.type!r} is not a type the authorization model defines")
    relation = _validated_relation(body.type, body.relation)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    subject = caller_subject(token)
    try:
        listing = await fga_reads.list_fga_user_objects(client, fga_user=asked, relation=relation, object_type=body.type, contextual_tuples=membership)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_LIST_OBJECTS, AuditOutcome.FAILURE, subject=subject, resource=f"{body.type}:", reason="authz_unavailable")
        raise
    # Enumerating one subject's whole reach is an estate-wide ACL disclosure, same tier as access_tuples_read.
    audit(
        AuditAction.ACCESS_LIST_OBJECTS,
        AuditOutcome.SUCCESS,
        subject=subject,
        resource=f"{body.type}:",
        grantee=user,
        relation=relation,
        delivered=len(listing.objects),
        truncated=listing.truncated,
    )
    roots = await object_names.index_roots(database, settings)
    names = await run_in_threadpool(partial(object_names.current_names, settings, database, listing.objects, roots=roots))
    return AccessListObjectsResponse(objects=listing.objects, user=user, relation=relation, type=body.type, truncated=listing.truncated, names=names)


@management_router.post("/list-users")
async def list_access_users(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessListUsersRequest
) -> AccessListUsersResponse:
    """ "Who can do this?" — every subject holding ``relation`` on ``object``, effective access included.

    The inverse of list-objects and the primitive a revoke needs BEFORE it writes: a tuple sitting high in
    the hierarchy can revoke access for many principals at once, and "are you sure?" is not an answer to
    "how many". Subjects come back fully qualified so a userset is never mistaken for a user. A table or namespace may be
    named by its name or its uuid; ``object`` names the uuid object asked about and ``name`` its name ([[LH-591]]).
    """
    relation = _validated_relation(_validated_object(body.object), body.relation)
    obj, name = await _named(resolver, settings, body.object, database=database)
    if body.user_type not in _model_types():
        raise InvalidInputError(f"{body.user_type!r} is not a type the authorization model defines")
    if body.user_relation is not None and body.user_relation not in _defined_relations(body.user_type):
        raise InvalidInputError(f"{body.user_relation!r} is not a relation the model defines on {body.user_type}")
    if body.user_relation is not None:
        userset_members.require_a_member(body.user_type, body.user_relation)
    subject = caller_subject(token)
    try:
        listed = await fga_reads.list_fga_users(
            client,
            relation=relation,
            obj=obj,
            user_type=body.user_type,
            user_relation=body.user_relation,
        )
        # A userset is listed only where its members hold the relation (`userset_members`).
        users = await userset_members.held_by_members(client, listed, relation=relation, obj=obj)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_LIST_USERS, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    audit(AuditAction.ACCESS_LIST_USERS, AuditOutcome.SUCCESS, subject=subject, resource=obj, relation=relation, delivered=len(users))
    # ListUsers has no pagination and the server truncates silently at listUsersMaxResults — an
    # under-reported access review must never render as a complete one, so the ceiling rides the wire.
    return AccessListUsersResponse(
        users=users,
        object=obj,
        name=name,
        relation=relation,
        user_type=body.user_type,
        user_relation=body.user_relation,
        truncated=len(listed) >= fga_reads.LIST_USERS_SERVER_CAP,
    )


@management_router.post("/expand")
async def expand_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessExpandRequest
) -> AccessExpandResponse:
    """WHY a relation resolves — the userset tree, optionally followed through the cascade.

    Check answers yes/no and list-users answers who; neither says through WHICH rung or WHICH parent hop,
    so a permission derived over three objects is indistinguishable from a direct grant — and they have
    very different blast radii. This returns the derivation itself, keeping OpenFGA's own operators
    (``union`` / ``intersection`` / ``difference``) rather than flattening them away: the operator is
    frequently the whole explanation for a surprising grant.

    ``depth`` is server-side on purpose. Walking the chain client-side costs one estate-gated, audited
    round trip per hop under the browser client's fixed timeout; here it is one gate, one audit row, and
    one response. A table or namespace may be named by its name or its uuid; ``object`` names the uuid object expanded
    and ``name`` its name ([[LH-591]]).
    """
    relation = _validated_relation(_validated_object(body.object), body.relation)
    obj, name = await _named(resolver, settings, body.object, database=database)
    depth = max(1, min(body.depth, fga_reads.MAX_EXPAND_TREE_DEPTH))
    subject = caller_subject(token)
    try:
        tree = await fga_reads.expand_tree(client, relation=relation, obj=obj, max_depth=depth)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_EXPAND, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    audit(AuditAction.ACCESS_EXPAND, AuditOutcome.SUCCESS, subject=subject, resource=obj, relation=relation, depth=depth)
    # An empty tree ({}) means the relation resolves to nothing here — a real answer, distinct from the
    # 503 an outage raises above. Keep them distinguishable on the wire: null tree, never a silent {}.
    return AccessExpandResponse(
        tree=AccessExpandNode.model_validate(tree) if tree else None,
        object=obj,
        name=name,
        relation=relation,
        depth=depth,
    )


@management_router.post("/simulate")
async def simulate_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessSimulateRequest
) -> AccessSimulateResult:
    """ "Would this grant do what I think?" — a Check evaluated as if ``hypothetical`` existed.

    Nothing is written. OpenFGA's contextual tuples are per-request, so the store is untouched and the
    simulation owes no cleanup. This exists because the model is CONCENTRIC: a grant three levels up
    cascades to every child, and predicting that by reading the DSL is exactly the reasoning humans get
    wrong. The only way to find out today is to write the tuple and look — which on an authorization
    store is a change you then have to remember to undo.

    Returns the DELTA. ``allowed`` alone cannot be acted on: a grant that changes nothing and a grant
    that unlocks access both answer true. ``baseline`` is the same Check WITHOUT the hypothesis, so the
    caller can distinguish "this is what changes the answer" from "this grant is a no-op" — and the
    second is the more common finding.

    Every hypothetical tuple is validated exactly like a real write (``_validated_write_tuple``): a
    derived ``can_*`` or an unknown type is a clean 400 here rather than a confusing OpenFGA rejection,
    and — more importantly — a hypothesis this API would refuse to write must not be simulatable, or
    the answer describes a grant that cannot exist. A table or namespace, the checked one and each hypothesis's, may be
    named by its name or its uuid, and is asked about as its uuid object ([[LH-591]]).
    """
    relation = _validated_relation(_validated_object(body.object), body.relation)
    obj, name = await _named(resolver, settings, body.object, database=database)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    # Validated, not merely parsed — same gate a real write clears.
    hypothetical = [_validated_write_tuple(t.model_copy(update={"object": await _held_object(resolver, t.object)}), evaluated=True) for t in body.hypothetical]
    subject = caller_subject(token)
    try:
        # Two checks, one round trip each. The baseline cannot be skipped when `hypothetical` is empty
        # either: the caller still asked for a delta, and answering with allowed == baseline is the
        # honest shape rather than a special case that returns a different meaning.
        baseline = await fga_reads.check_fga_user(client, fga_user=asked, relation=relation, obj=obj, contextual_tuples=membership)
        allowed = (
            baseline
            if not hypothetical
            else await fga_reads.check_fga_user(client, fga_user=asked, relation=relation, obj=obj, contextual_tuples=[*membership, *hypothetical])
        )
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_SIMULATE_HYPOTHETICAL, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    # Probing the graph IS disclosing it, hypothetically or not — same tier as access_simulate, but a
    # distinct action so a compliance query can tell a what-if apart from a live check.
    audit(AuditAction.ACCESS_SIMULATE_HYPOTHETICAL, AuditOutcome.SUCCESS, subject=subject, resource=obj, relation=relation, hypotheticals=len(hypothetical))
    return AccessSimulateResult(
        allowed=allowed,
        baseline=baseline,
        checked=NamedAccessTuple(user=user, relation=relation, object=obj, name=name),
        hypothetical=[_as_access_tuple(t) for t in hypothetical],
    )


def _principal_key(principal: str) -> str:
    """``principal`` when it names an identity provider and a subject (``<idp-id>~<subject>``), else a 400."""
    if not is_principal(principal):
        raise InvalidInputError(f"{principal[:128]!r} is not a principal: one is '<idp-id>~<subject>'")
    return principal


#: A principal key in a path: the identity provider's id and the subject it vouched for.
PrincipalPath = Annotated[str, Path(description="the principal, '<idp-id>~<subject>' (e.g. 'dex~alice')")]


async def _declared_naming(user: str, settings: Settings) -> list[str]:
    """The grants the mounted declaration names ``user`` in, each as ``<relation> on <object>``: the catalog's converge
    writes them back on its next tick. A declaration the catalog cannot read names nobody, since the converge then
    writes nothing from it either."""
    if not settings.declaration_file:
        return []
    try:
        declared = await run_in_threadpool(declaration.load, settings.declaration_file)
    except declaration.DeclarationUnreadableError:
        return []
    tuples = declared.tuples(root=settings.fga_root_object, estate_warehouse=settings.fga_default_warehouse_object)
    return sorted(f"{t.relation} on {t.object}" for t in tuples if t.user == user)


def _role_uuid(obj: str) -> uuid.UUID | None:
    """The uuid of a role the role doors made, from its object; ``None`` for any other object, a role the raw tuple
    door named by another id among them."""
    kind, _, role_id = obj.partition(":")
    return uuid.UUID(role_id) if kind == "role" and is_spelled_as_a_uuid(role_id) else None


async def _declared_by_resources(user: str, naming: list[fga_writes.ClientTuple], database: Database) -> list[str]:
    """The grants the declaring identity recorded for ``user`` and the roles git declares that hold it, each as
    ``<relation> on <object>``: the rask operator writes each back at its next recheck of the resource declaring it."""
    held_in = [role_id for t in naming if t.relation == roles.ASSIGNEE and (role_id := _role_uuid(t.object)) is not None]
    async with database.reading() as session:
        granted = await declaration.identity_grants_to(session, user)
        declared_roles = await roles.declared_roles(session, among=held_in) if held_in else []
    return [f"{g.relation} on {g.object}" for g in granted] + [f"{roles.ASSIGNEE} on {roles.role_object(role.id)}" for role in declared_roles]


def _refuse_a_principal_git_declares(key: str, naming: list[fga_writes.ClientTuple], settings: Settings, *, in_git: list[str]) -> None:
    """Refuse (400, code 13) a principal the next upgrade or boot would grant again, naming where it is declared.

    The catalog's declaration grants a person's rung on the estate root (``auth.bootstrapAdmin``) and the release's
    machine roles there (the root's relations only a user holds directly, `fga_model.machine_relations`); only the catalog's own
    seed and that declaration write a warehouse ``maintenance`` tuple; the catalog grants the accounts its settings name
    at boot. A machine role on the estate root
    naming anyone else was made at a door ([[LH-563]]), so it is revoked like any grant. Judging the tuples rather than a
    list the chart renders keeps the catalog naming no client. A principal git names (``in_git``) is refused for the same
    reason: one the mounted declaration names (the declaring identity's ``operator`` among them) the converge writes back,
    and one a resource grants or puts in a role the rask operator writes back at its next recheck.
    """
    if in_git:
        raise InvalidInputError(f"{key} is named by what git declares ({', '.join(in_git)}): remove it from the values or the resources that declare it")
    if key in settings.fga_maintainers:
        raise InvalidInputError(f"{key} is an account the catalog grants from its settings at boot: remove it from the values that name it")
    machine = fga_model.machine_relations(settings.fga_root_object.partition(":")[0])
    declared = (t for t in naming if (t.object == settings.fga_root_object and t.relation not in machine) or t.relation == _MAINTENANCE)
    if authorities := sorted(f"{t.relation} on {t.object}" for t in declared):
        raise InvalidInputError(
            f"{key} holds an estate authority git declares ({', '.join(authorities)}): remove it from the values that "
            "declare it (auth.bootstrapAdmin, the release's services), or revoke those tuples first"
        )


@management_router.delete("/principals/{principal:path}")
async def delete_principal(
    *, principal: PrincipalPath, client: EstateFgaClient, announcer: AnnouncerDep, database: DatabaseDep, settings: SettingsDep, token: CurrentToken
) -> PrincipalDeleted:
    """Offboard one principal: revoke every tuple naming it, record it deleted, announce ``principal_deleted`` ([[LH-233]]).

    A grant is a tuple naming the principal on an object of any type, written by whichever door made it, so the door
    reads them type by type rather than trusting any one door's list. It never strands an administration: a principal
    who is the last person a project's ``admin`` reaches, directly or through its roles, is refused before anything
    is revoked (:func:`subject_tuples.refuse_stranding`), and each project ``admin`` and role assignment goes through the
    store-arbitrated removal its own door uses, which refuses again should another change strand the project meanwhile;
    what was revoked before that stays revoked, and calling the door again finishes. The estate admin cannot offboard themselves, since the rung this door asks would go with
    them, and a principal whose grants git declares, in the estate's declaration or in a resource the rask operator
    reconciles, is refused (:func:`_refuse_a_principal_git_declares`). Re-running the door
    revokes whatever was granted since, keeps the first deletion's record and announces again. The announcement is filed
    before the revoke and sent once the deletion is recorded, so a door failing after the record still announces it
    ([[LH-576]]). ``revoked`` counts the tuples this call removed.
    """
    key = _principal_key(principal)
    actor = caller_subject(token)
    if token is not None and token.subject == key:
        raise InvalidInputError("an estate admin cannot offboard themselves: the rung this door asks would go with them")
    user = fga_ids.user_object(key)
    naming = await subject_tuples.tuples_naming(client, user)
    in_git = await _declared_naming(user, settings) + await _declared_by_resources(user, naming, database)
    _refuse_a_principal_git_declares(key, naming, settings, in_git=in_git)
    await subject_tuples.refuse_stranding(client, user, naming, who=key)
    deleted = CatalogControlEvent(
        action="principal_deleted",
        object_type="principal",
        object_id=user,
        actor=actor_of(token),
        extra={"subject": user, "revoked": len(naming)},
    )
    told = Announcement(evidence=PrincipalRecorded(principal=key), message=ControlMessage(event=deleted))
    async with announcer.announcing(door="delete_principal", target=user, announcements=[told]) as filing:
        revoked = len(await subject_tuples.revoke_naming(client, user, naming, actor=actor, origin="principal_delete"))
        # Committed when the block returns, the announcement owed with the record, before it is sent and before the door
        # answers: the record and its announcement commit together or not at all.
        async with database.writing() as session:
            record = await principals.record_deletion(session, key, deleted_by=actor)
            owed = await filing.owe(session, told)
        audit(AuditAction.PRINCIPAL_DELETE, AuditOutcome.SUCCESS, subject=actor, resource=user, revoked=revoked)
        await filing.sent(owed)
    return PrincipalDeleted(record=record, revoked=revoked)


@management_router.get("/principals/{principal:path}")
async def read_principal(principal: PrincipalPath, database: DatabaseDep) -> PrincipalRecord:
    """The deletion record of an offboarded principal; 404 for one the door never removed."""
    key = _principal_key(principal)
    async with database.reading() as session:
        record = await principals.read_record(session, key)
    if record is None:
        raise PrincipalRecordNotFoundError(f"no principal {principal[:128]!r} was offboarded")
    return record
