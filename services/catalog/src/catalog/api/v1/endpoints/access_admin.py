"""The endpoints with which an estate admin reads and edits the authorization store itself.

Each type, relation and condition a caller names is checked against the model first. OpenFGA would refuse an unknown one with
a 400 that reaches the caller as a 503, or that a write takes for a duplicate and reports as done.
"""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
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
from catalog.api.authz import decisions, door_gates, grant_authority, raw_tuples, userset_members
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import EVENT_LOOKUP_TIMEOUT_SECONDS, DatabaseDep, FgaClientDep, Resolver, ResolverDep, SettingsDep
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
from catalog.services.row_holds import GrantedTuple, standing_while_granted
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_model, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.principal import is_principal
from lakehouse.governed.settings import FgaSettings


log = logging.getLogger(__name__)


#: The largest page OpenFGA serves; it refuses a larger one.
_MAX_PAGE_SIZE = fga_reads.READ_PAGE_SIZE
#: The warehouse relation that only the catalog itself writes.
_MAINTENANCE = "maintenance"


@lru_cache
def _model_types() -> frozenset[str]:
    """Every type the model defines."""
    return frozenset(td["type"] for td in fga_model.load_model()["type_definitions"])


@lru_cache
def _defined_relations(fga_type: str) -> frozenset[str]:
    """Every relation the model defines on the type, which a check may ask about."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            return frozenset(td.get("relations") or {})
    return frozenset()


@lru_cache
def _assignable_relations(fga_type: str) -> frozenset[str]:
    """The relations on the type that a tuple may name, which leaves out the derived `can_*` permissions."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            meta = (td.get("metadata") or {}).get("relations") or {}
            return frozenset(r for r, m in meta.items() if m.get("directly_related_user_types"))
    return frozenset()


@lru_cache
def _model_dsl() -> str:
    """The model's source text. Blocking on the first call."""
    return fga_model.load_model_dsl()


@lru_cache
def _model_conditions() -> dict[str, dict[str, str]]:
    """Each condition's parameters and their types, in short form: `TYPE_NAME_TIMESTAMP` becomes `timestamp`."""
    out: dict[str, dict[str, str]] = {}
    for name, spec in (fga_model.load_model().get("conditions") or {}).items():
        params = (spec or {}).get("parameters") or {}
        out[name] = {p: str(v.get("type_name", "")).removeprefix("TYPE_NAME_").lower() for p, v in params.items()}
    return out


@lru_cache
def _conditions_for(fga_type: str, relation: str) -> frozenset[str]:
    """The conditions the relation may be granted with, none when it can only be granted permanently."""
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] != fga_type:
            continue
        meta = ((td.get("metadata") or {}).get("relations") or {}).get(relation) or {}
        return frozenset(t["condition"] for t in meta.get("directly_related_user_types") or [] if t.get("condition"))
    return frozenset()


def _validated_object(obj: str) -> str:
    """The object as given; refused unless it is `<type>:<id>` with a type the model defines."""
    obj_type, sep, obj_id = obj.partition(":")
    if not sep or not obj_id:
        raise InvalidInputError(f"object must be '<type>:<id>', got {obj!r}")
    if obj_type not in _model_types():
        raise InvalidInputError(f"{obj_type!r} is not a type the authorization model defines")
    return obj


#: The types OpenFGA holds by uuid and callers address by name, each with the error for a name nothing has.
_NOT_FOUND: Final[frozendict[str, type[TableNotFoundError | NamespaceNotFoundError]]] = frozendict(
    {"table": TableNotFoundError, "namespace": NamespaceNotFoundError}
)


def _name_segments(obj: str) -> list[str] | None:
    """The name a table or namespace was given by, or `None` where `obj` is an id: a uuid, or any other type's object."""
    obj_type, _, obj_id = obj.partition(":")
    return None if obj_type not in _NOT_FOUND or is_spelled_as_a_uuid(obj_id) else parse_identifier(obj_id)


async def _held_object(resolver: Resolver, obj: str) -> str:
    """The object a caller named, as OpenFGA holds it: a table or namespace by its uuid, which the caller may give as a name.

    An id that looks like a uuid is never read as a name, so a namespace named after another object's uuid cannot stand in
    for it.

    Raises:
        InvalidInputError: It is not `<type>:<id>` of a type the model defines, has an id OpenFGA does not take, or names a
            warehouse as a namespace.
        TableNotFoundError: No table has the name.
        NamespaceNotFoundError: No namespace has the name.
        UnidentifiedObjectError: The object has no uuid.
    """
    obj_type, _, obj_id = _validated_object(obj).partition(":")
    if (segments := _name_segments(obj)) is None:
        if not fga_ids.is_object_id(obj):
            raise InvalidInputError(f"{obj[:128]!r} names no object: an id holds no space, ':' or '#', and an object at most 256 characters")
        return obj if obj_type not in _NOT_FOUND else f"{obj_type}:{obj_id.lower()}"
    if obj_type == "namespace" and len(segments) == 1:
        raise InvalidInputError(f"'{obj_id}' names a warehouse, not a namespace: ask about warehouse:{obj_id}")
    held = await resolver.object(obj_type, segments)
    if held is None:
        raise _NOT_FOUND[obj_type](f"{obj_type} not found: {obj_id}")
    return held


async def _named(resolver: Resolver, settings: CatalogStore, obj: str, *, database: Database) -> tuple[str, str | None]:
    """The object a caller named, as OpenFGA holds it, and the name it has now."""
    held = await _held_object(resolver, obj)
    return held, await _name_now(settings, obj, held, database=database)


async def _name_now(settings: CatalogStore, obj: str, held: str, *, database: Database) -> str | None:
    """The current name of the table or namespace a caller gave as `obj` and OpenFGA holds as `held`.

    `None` for any other type, and for an object that is gone or whose name cannot be read. Looking up a namespace given by
    its uuid reads the index of every warehouse.
    """
    obj_type, _, obj_id = obj.partition(":")
    if obj_type not in _NOT_FOUND:
        return None
    if not is_spelled_as_a_uuid(obj_id):
        return fga_ids.canonical_object_id(parse_identifier(obj_id))
    roots = await object_names.index_roots(database, settings)
    names = await run_in_threadpool(partial(object_names.current_names, settings, database, [held], roots=roots))
    return names.get(held)


async def _name_to_announce(settings: CatalogStore, obj: str, held: str, *, database: Database) -> str | None:
    """`_name_now`, or `None` after `EVENT_LOOKUP_TIMEOUT_SECONDS`, the longest a revoke waits here for a silent store."""
    try:
        async with asyncio.timeout(EVENT_LOOKUP_TIMEOUT_SECONDS):
            return await _name_now(settings, obj, held, database=database)
    except TimeoutError:
        log.warning("tuple_object_name_unread", extra={"object": held})
        return None


def _qualified_subject(user: str) -> str:
    """The OpenFGA user a caller named: a bare id is a principal, and an object or userset stays as it is."""
    return fga_ids.grantee_object(user)


def _tuple_user(user: str, *, evaluated: bool) -> str:
    """The OpenFGA user a tuple names.

    A delete keeps a `user:<id>` that is no valid principal as it is written, since a stored grant to one could not be
    revoked otherwise.
    """
    kind, typed, stored = user.partition(":")
    if not evaluated and typed and kind == "user" and not is_principal(fga_ids.subject_of(stored)):
        return user
    return _qualified_subject(user)


async def _require_fga_client(client: FgaClientDep) -> OpenFgaClient:
    """The OpenFGA client, typed as present."""
    return decisions.require_wired(client)


EstateFgaClient = Annotated[OpenFgaClient, Depends(_require_fga_client)]


async def estate_gate(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_administer_authz` on the estate root: 401, 403, 406 with authorization off, or 503.

    It is asked on the whole estate because the store holds every project's grants.
    """
    decisions.require_fga(context.settings, context.client, feature="FGA administration")
    await door_gates.require_relation(context, relation="can_administer_authz", obj=context.settings.fga_root_object)


#: The check is on the router, so that a new route cannot be added without it.
management_router = APIRouter(prefix="/management/v1/access", tags=["access"], dependencies=[Depends(estate_gate)])


@management_router.get("/tuples")
async def read_access_tuples(
    *,
    client: EstateFgaClient,
    resolver: ResolverDep,
    settings: SettingsDep,
    database: DatabaseDep,
    token: CurrentToken,
    object_type: Annotated[str | None, Query(description="Only tuples on objects of this type, such as `table`. Needs `user`.")] = None,
    user: Annotated[
        str | None, Query(description="Only this subject's tuples: a principal, or a userset such as `role:<id>#assignee`. Needs `object` or `object_type`.")
    ] = None,
    object: Annotated[
        str | None, Query(description="Only tuples on this object, as `<type>:<id>`. A table or namespace may be given by its name or its uuid.")
    ] = None,
    page_size: Annotated[int | None, Query(ge=1, le=_MAX_PAGE_SIZE)] = None,
    continuation: Annotated[str | None, Query(description="The `continuation` of the previous page.")] = None,
) -> AccessTuplesPage:
    """List the stored authorization tuples, a page at a time.

    Requires `can_administer_authz` on the estate. Filter by `object`, by `user` with `object` or `object_type`, or not
    at all. Each table and namespace is answered with its current name. Refused with 400 for `user` or `object_type`
    alone and for an unknown type, and with 404 when a table or namespace given by its name does not exist.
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
        obj_filter = None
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
    audit(AuditAction.ACCESS_TUPLES_READ, AuditOutcome.SUCCESS, subject=subject, resource=resource, delivered=len(tuples))
    roots = await object_names.index_roots(database, settings)
    names = await run_in_threadpool(partial(object_names.current_names, settings, database, [t.object for t in tuples], roots=roots))
    return AccessTuplesPage(
        tuples=[_as_access_tuple(t, name=names.get(t.object)) for t in tuples],
        continuation=next_token,
    )


def _as_access_tuple(t: fga_writes.ClientTuple, *, name: str | None = None) -> NamedAccessTuple:
    """The tuple as it is answered, with its condition: without it a temporary grant would read as permanent."""
    condition = None
    if (c := getattr(t, "condition", None)) is not None and getattr(c, "name", None):
        condition = TupleCondition(name=c.name, context=dict(getattr(c, "context", None) or {}))
    since = t.since if isinstance(t, fga_reads.StoredTuple) else None
    return NamedAccessTuple(user=t.user, relation=t.relation, object=t.object, condition=condition, name=name, since=since)


def _validated_write_tuple(body: AccessTuple, *, evaluated: bool) -> fga_writes.ClientTuple:
    """The tuple a caller named, checked against the model.

    `evaluated` is false for a delete, which OpenFGA resolves by key alone. Only an evaluated tuple is refused for carrying
    the check's clock, or a subject the model does not let the relation name: refusing either in a delete would leave such a
    stored grant impossible to revoke.

    Raises:
        InvalidInputError: The model does not allow the relation, subject or condition, or a condition parameter is missing
            or unknown.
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
        # A condition stored without a parameter makes OpenFGA fail every later check of the object.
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
        condition_name = body.condition.name if body.condition is not None else None
        grant_authority.refuse_a_subject_the_model_does_not_name(tup.user, fga_type=fga_type, relation=body.relation, condition=condition_name)
        fga_reads.reject_stored_clock([tup])
    return tup


class _TupleChange(BaseModel):
    """What an endpoint does to the store, and how it audits and announces it."""

    model_config = ConfigDict(frozen=True)

    evaluated: bool
    event: AuditAction
    action: Literal["grant_added", "grant_revoked"]
    door: str


_WRITE = _TupleChange(evaluated=True, event=AuditAction.ACCESS_TUPLE_WRITE, action="grant_added", door="access_tuple_write")
_DELETE = _TupleChange(evaluated=False, event=AuditAction.ACCESS_TUPLE_DELETE, action="grant_revoked", door="access_tuple_delete")


def _hold(database: Database, granted: GrantedTuple) -> AbstractAsyncContextManager[None]:
    """The hold on a project's or a warehouse's row that a tuple on it is written inside.

    A delete of the object then finds the tuple. The estate's own warehouse has no row and is never deleted.
    """
    kind, _, object_id = granted.tuple.object.partition(":")
    if kind == "project":
        return standing_while_granted(database, kind="project", object_id=object_id, granted=granted)
    if kind == "warehouse" and granted.tuple.object != FgaSettings.fga_default_warehouse_object:
        return standing_while_granted(database, kind="warehouse", object_id=object_id, granted=granted)
    return nullcontext()


async def _change_tuple(
    granted: GrantedTuple,
    announcer: Announcer,
    token: Caller | None,
    *,
    change: _TupleChange,
    name: str | None,
    store: fga_writes.TupleStore,
    held_in: Database | None = None,
) -> AccessTuple:
    """Write or delete one tuple and announce it. A tuple that stands as asked, or a delete of none, is audited and not announced.

    `name` is the object's, where it has one beside its id. `held_in` is the database holding the object's row, for a write
    that a delete of the object must not miss.
    """
    client, tup, actor = granted.client, granted.tuple, granted.actor
    condition = getattr(tup, "condition", None)
    told = announcing.grant_announcement(
        tup,
        action=change.action,
        actor=actor_of(token),
        object_name=name,
        extra={"condition": condition.name, "condition_context": condition.context} if condition is not None else None,
    )
    async with announcer.announcing(door=change.door, target=tup.object, announcements=[told]) as filing:
        try:
            if change is _WRITE and await fga_writes.is_stored(client, tup):
                audit(change.event, AuditOutcome.SUCCESS, subject=actor, resource=tup.object, grantee=tup.user, relation=tup.relation, changed="nothing")
                return _as_access_tuple(tup)
            async with nullcontext() if held_in is None else _hold(held_in, granted):
                stored = await store(client, [tup], actor=actor, origin="admin_api")
        except ServiceUnavailableError:
            # `store` audits its own success, but not its failure.
            audit(change.event, AuditOutcome.FAILURE, subject=actor, resource=tup.object, grantee=tup.user, relation=tup.relation)
            raise
        # A delete answers the tuples it removed.
        if change is _WRITE or stored:
            await filing.send(told)
    return _as_access_tuple(tup)


#: The estate role that may change what git declares (ADR 0235), so only git may name who holds it.
_NAMED_BY_GIT: Final = declaration.DECLARING_ROLE


def _refuse_the_role_git_names(body: AccessTuple, settings: FgaSettings, token: Caller | None) -> None:
    """Refuse a write of the role only git may name, audited as a denial.

    Raises:
        PermissionDeniedError: The tuple names that role on the estate root.
    """
    if (body.relation, body.object) == (_NAMED_BY_GIT, settings.fga_root_object):
        _audit_refusal(body, token, reason="managed_by_git")
        raise PermissionDeniedError(f"{_NAMED_BY_GIT!r} on {settings.fga_root_object} is named by the estate's declaration in git, not written at a door")


def _audit_refusal(body: AccessTuple, token: Caller | None, *, reason: str) -> None:
    """Audit a refusal made after the router's check has already audited the caller as allowed."""
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, subject=caller_subject(token), resource=body.object, grantee=body.user, relation=body.relation, reason=reason)


#: The relations the catalog keeps for itself: the tuple migrations it has run, and a revision per project's admins.
_BOOKKEEPING: Final = fga_reads.BOOKKEEPING_RELATIONS


def _refuse_bookkeeping(body: AccessTuple, token: Caller | None) -> None:
    """Refuse a change of the catalog's bookkeeping, audited as a denial.

    A changed record would skip or repeat a migration, or refuse the next change of a project's admins.

    Raises:
        PermissionDeniedError: The tuple names a bookkeeping relation.
    """
    if body.relation in _BOOKKEEPING:
        _audit_refusal(body, token, reason="catalog_bookkeeping")
        raise PermissionDeniedError(f"{body.relation!r} is the catalog's bookkeeping, not written or deleted at a door")


@management_router.post("/tuples")
async def write_access_tuple(
    *,
    client: EstateFgaClient,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    settings: SettingsDep,
    database: DatabaseDep,
    token: CurrentToken,
    body: AccessTuple,
) -> AccessTuple:
    """Write one authorization tuple, and answer it as stored.

    Requires `can_administer_authz` on the estate. A tuple that is already stored is accepted again. A table or namespace may
    be given by its name and is stored by its uuid.

    Refused with 400 for a type or relation the model does not define, a `can_*` permission, which is derived and
    cannot be stored, a subject the relation cannot name, or a condition the relation does not take or that lacks a
    parameter. Refused with 400 too for a role of a project on anything that is not that project's, the estate included,
    because the project's own managers decide who is in the role, for a `project` or `child` relation that ties a role or
    a warehouse to a project it is not in, and for a role nested in itself or in a chain of more than 10 roles. Refused with 404 when
    the `object` does not exist, and with 400 when the `user` is a role that does not exist; with 409 when the project or
    warehouse is being deleted; and with 403 for the relations `tuple_migration` and `admin_revision`, which the catalog keeps
    for itself, and for the estate role `operator`, which only git may name.
    """
    _refuse_the_role_git_names(body, settings, token)
    _refuse_bookkeeping(body, token)
    fga_ids.require_a_named_issuer(_qualified_subject(body.user), settings.named_idp_ids)
    tup = _validated_write_tuple(body.model_copy(update={"object": await _held_object(resolver, body.object)}), evaluated=True)
    await raw_tuples.refuse_a_write(client, resolver, tup, named=_name_segments(body.object))
    granted = GrantedTuple(client=client, tuple=tup, actor=caller_subject(token))
    name = await _name_to_announce(settings, body.object, tup.object, database=database)
    return await _change_tuple(granted, announcer, token, change=_WRITE, name=name, store=fga_writes.write_tuples, held_in=database)  # noqa: TID251


@management_router.delete("/tuples")
async def delete_access_tuple(
    *,
    client: EstateFgaClient,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    settings: SettingsDep,
    database: DatabaseDep,
    token: CurrentToken,
    body: NamedAccessTuple,
) -> AccessTuple:
    """Delete one authorization tuple, and answer it as removed.

    Requires `can_administer_authz` on the estate. A tuple that is not stored is answered the same way. The body may be a
    tuple as the list answered it: its `name` and `since` are not read, and `object` decides what is revoked.

    Refused with 400 for a type or relation the model does not define or that no tuple can name, 404 when the table or
    namespace named does not exist, and 403 for the relations `tuple_migration` and `admin_revision`, which the catalog keeps
    for itself.
    """
    _refuse_bookkeeping(body, token)
    held = AccessTuple(user=body.user, relation=body.relation, object=await _held_object(resolver, body.object), condition=body.condition)
    granted = GrantedTuple(client=client, tuple=_validated_write_tuple(held, evaluated=False), actor=caller_subject(token))
    name = await _name_to_announce(settings, body.object, held.object, database=database)
    return await _change_tuple(granted, announcer, token, change=_DELETE, name=name, store=fga_writes.delete_tuples)  # noqa: TID251


@management_router.get("/model")
async def get_access_model(client: EstateFgaClient) -> AccessModelResponse:
    """Return the authorization model as text, its id, and the parameters of its conditions.

    Requires `can_administer_authz` on the estate.
    """
    model_id = client.get_authorization_model_id() or ""
    return AccessModelResponse(
        dsl=await run_in_threadpool(_model_dsl),
        authorization_model_id=model_id,
        conditions={name: dict(params) for name, params in _model_conditions().items()},
    )


@management_router.post("/check")
async def check_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessCheckBody
) -> AccessCheckResult:
    """Check whether a subject holds a relation on an object of any type.

    Requires `can_administer_authz` on the estate. A table or namespace may be given by its name or its uuid, and `checked`
    answers which object was asked about. A userset such as `role:<id>#assignee` is checked as a member who holds nothing
    else. `context` gives the values a condition reads: set `current_time` to ask about another moment than now.

    Refused with 400 for a type or relation the model does not define, and with 404 when a table or namespace given by
    its name does not exist.
    """
    fga_type = _validated_object(body.object).partition(":")[0]
    if body.relation not in _defined_relations(fga_type):
        raise InvalidInputError(f"{body.relation!r} is not a relation the model defines on {fga_type}")
    obj, name = await _named(resolver, settings, body.object, database=database)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    subject = caller_subject(token)
    context = body.context.model_dump(mode="json", exclude_none=True)
    try:
        allowed = await fga_reads.check_fga_user(client, fga_user=asked, relation=body.relation, obj=obj, contextual_tuples=membership, context=context)
    except ServiceUnavailableError:
        audit(
            AuditAction.ACCESS_SIMULATE, AuditOutcome.FAILURE, subject=subject, resource=obj, grantee=user, relation=body.relation, reason="authz_unavailable"
        )
        raise
    audit(AuditAction.ACCESS_SIMULATE, AuditOutcome.SUCCESS, subject=subject, resource=obj, grantee=user, relation=body.relation, allowed=allowed)
    checked = NamedAccessTuple(user=user, relation=body.relation, object=obj, name=name)
    return AccessCheckResult(allowed=allowed, checked=checked)


def _validated_relation(obj_or_type: str, relation: str) -> str:
    """The relation as given; refused unless the model defines it on the type."""
    fga_type = obj_or_type.partition(":")[0]
    if relation not in _defined_relations(fga_type):
        raise InvalidInputError(f"{relation!r} is not a relation the model defines on {fga_type}")
    return relation


@management_router.post("/list-objects")
async def list_access_objects(
    *, client: EstateFgaClient, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessListObjectsRequest
) -> AccessListObjectsResponse:
    """List the objects of a type on which a subject holds a relation, directly or through another grant.

    Requires `can_administer_authz` on the estate. A userset such as `role:<id>#assignee` is asked about as a member who holds
    nothing else. `names` gives the current name of each table and namespace, and `truncated` is true when the answer may be
    missing objects. Refused with 400 for a type or relation the model does not define.
    """
    if body.type not in _model_types():
        raise InvalidInputError(f"{body.type!r} is not a type the authorization model defines")
    relation = _validated_relation(body.type, body.relation)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    subject = caller_subject(token)
    try:
        listing = await fga_reads.list_fga_user_objects(
            client,
            fga_user=asked,
            relation=relation,
            object_type=body.type,
            contextual_tuples=membership,
        )
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_LIST_OBJECTS, AuditOutcome.FAILURE, subject=subject, resource=f"{body.type}:", reason="authz_unavailable")
        raise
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
    """List the subjects that hold a relation on an object, directly or through another grant.

    Requires `can_administer_authz` on the estate. `user_type` and `user_relation` choose the kind of subject listed, such as
    `user`, or `role` with `assignee`. A table or namespace may be given by its name or its uuid. `truncated` is true when the
    answer may be missing subjects. `also_held_beneath` is true when whoever holds a grant on something inside the object
    holds the relation too, and is not listed.

    Refused with 400 for a type or relation the model does not define, and with 404 when a table or namespace given by
    its name does not exist.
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
        users = await userset_members.held_by_members(client, listed.users, relation=relation, obj=obj)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_LIST_USERS, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    audit(AuditAction.ACCESS_LIST_USERS, AuditOutcome.SUCCESS, subject=subject, resource=obj, relation=relation, delivered=len(users))
    return AccessListUsersResponse(
        users=users,
        object=obj,
        name=name,
        relation=relation,
        user_type=body.user_type,
        user_relation=body.user_relation,
        truncated=listed.truncated,
        also_held_beneath=listed.also_held_beneath,
    )


@management_router.post("/expand")
async def expand_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessExpandRequest
) -> AccessExpandResponse:
    """Explain which grants give a relation on an object, as a tree.

    Requires `can_administer_authz` on the estate. The tree keeps the model's `union`, `intersection` and `difference`
    steps, and follows grants through parent objects up to `depth` steps. `tree` is `null` when nobody can hold the relation.
    A table or namespace may be given by its name or its uuid.

    Refused with 400 for a type or relation the model does not define, and with 404 when a table or namespace given by
    its name does not exist.
    """
    relation = _validated_relation(_validated_object(body.object), body.relation)
    obj, name = await _named(resolver, settings, body.object, database=database)
    subject = caller_subject(token)
    try:
        tree = await fga_reads.expand_tree(client, relation=relation, obj=obj, max_depth=body.depth)
    except ServiceUnavailableError:
        audit(AuditAction.ACCESS_EXPAND, AuditOutcome.FAILURE, subject=subject, resource=obj, reason="authz_unavailable")
        raise
    audit(AuditAction.ACCESS_EXPAND, AuditOutcome.SUCCESS, subject=subject, resource=obj, relation=relation, depth=body.depth)
    return AccessExpandResponse(
        tree=AccessExpandNode.model_validate(tree) if tree else None,
        object=obj,
        name=name,
        relation=relation,
        depth=body.depth,
    )


@management_router.post("/simulate")
async def simulate_access(
    *, client: EstateFgaClient, resolver: ResolverDep, settings: SettingsDep, database: DatabaseDep, token: CurrentToken, body: AccessSimulateRequest
) -> AccessSimulateResult:
    """Check a relation as if the tuples in `hypothetical` were stored, without storing them.

    Requires `can_administer_authz` on the estate. `allowed` is the answer with those tuples and `baseline` the answer without
    them, so the same value in both means the tuples change nothing for this check. A table or namespace may be given by its
    name or its uuid.

    Refused with 400 for a type or relation the model does not define and for a hypothetical tuple that could not be
    stored, and with 404 when a table or namespace given by its name does not exist.
    """
    relation = _validated_relation(_validated_object(body.object), body.relation)
    obj, name = await _named(resolver, settings, body.object, database=database)
    user = _qualified_subject(body.user)
    asked, membership = userset_members.as_a_member(user)
    hypothetical = [_validated_write_tuple(t.model_copy(update={"object": await _held_object(resolver, t.object)}), evaluated=True) for t in body.hypothetical]
    subject = caller_subject(token)
    try:
        baseline = await fga_reads.check_fga_user(client, fga_user=asked, relation=relation, obj=obj, contextual_tuples=membership)
        allowed = (
            baseline
            if not hypothetical
            else await fga_reads.check_fga_user(client, fga_user=asked, relation=relation, obj=obj, contextual_tuples=[*membership, *hypothetical])
        )
    except ServiceUnavailableError:
        audit(
            AuditAction.ACCESS_SIMULATE_HYPOTHETICAL,
            AuditOutcome.FAILURE,
            subject=subject,
            resource=obj,
            grantee=user,
            relation=relation,
            reason="authz_unavailable",
        )
        raise
    audit(
        AuditAction.ACCESS_SIMULATE_HYPOTHETICAL,
        AuditOutcome.SUCCESS,
        subject=subject,
        resource=obj,
        grantee=user,
        relation=relation,
        allowed=allowed,
        hypotheticals=len(hypothetical),
    )
    return AccessSimulateResult(
        allowed=allowed,
        baseline=baseline,
        checked=NamedAccessTuple(user=user, relation=relation, object=obj, name=name),
        hypothetical=[_as_access_tuple(t) for t in hypothetical],
    )


def _principal_key(principal: str) -> str:
    """The principal as given; refused unless it is `<idp-id>~<subject>`."""
    if not is_principal(principal):
        raise InvalidInputError(f"{principal[:128]!r} is not a principal: one is '<idp-id>~<subject>'")
    return principal


PrincipalPath = Annotated[
    str, Path(description="The principal, as `<idp-id>~<subject>`: the identity provider's id and the subject it vouches for, such as `dex~alice`.")
]


async def _declared_naming(user: str, settings: Settings) -> list[str]:
    """The grants of `user` in the estate's declaration, each as `<relation> on <object>`, which the catalog would write back.

    A declaration that cannot be read names nobody, since the catalog then writes nothing from it either.
    """
    if not settings.declaration_file:
        return []
    try:
        declared = await run_in_threadpool(declaration.load, settings.declaration_file)
    except declaration.DeclarationUnreadableError:
        return []
    tuples = declared.tuples(root=settings.fga_root_object, estate_warehouse=settings.fga_default_warehouse_object)
    return sorted(f"{t.relation} on {t.object}" for t in tuples if t.user == user)


def _role_uuid(obj: str) -> uuid.UUID | None:
    """The uuid of a role object, or `None` for any other object and for a role whose id is no uuid."""
    kind, _, role_id = obj.partition(":")
    return uuid.UUID(role_id) if kind == "role" and is_spelled_as_a_uuid(role_id) else None


async def _declared_by_resources(user: str, naming: Sequence[fga_writes.ClientTuple], database: Database) -> list[str]:
    """The grants and role memberships of `user` that git's resources declare, which the operator would write back."""
    held_in = [role_id for t in naming if t.relation == roles.ASSIGNEE and (role_id := _role_uuid(t.object)) is not None]
    async with database.reading() as session:
        granted = await declaration.identity_grants_to(session, user)
        declared_roles = await roles.declared_roles(session, among=held_in) if held_in else []
    return [f"{g.relation} on {g.object}" for g in granted] + [f"{roles.ASSIGNEE} on {roles.role_object(role.id)}" for role in declared_roles]


def _refuse_a_principal_git_declares(key: str, naming: Sequence[fga_writes.ClientTuple], settings: Settings, *, in_git: list[str]) -> None:
    """Refuse a principal whose grants would be written again from git or the catalog's settings.

    A machine role on the estate root that git does not declare was granted through the API, so it is revoked like any other.

    Raises:
        InvalidInputError: It names where the principal is declared.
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
    """Offboard a person or account: revoke every grant to it, on any object, and record the deletion.

    Requires `can_administer_authz` on the estate. `revoked` counts the grants this call removed. Calling it again revokes
    what was granted since and keeps the first deletion's record; one that finds nothing to revoke is not announced again.

    Refused with 400 for a malformed principal, for the caller itself, and for a principal that git or the catalog's settings
    declare, which must be removed there first; and with 409 (code 14) when it is the last admin of a project. That is
    checked before anything is revoked, and again for each grant. A call that fails after that leaves some grants revoked:
    call it again to finish.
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
        async with database.writing() as session:
            record, recorded = await principals.record_deletion(session, key, deleted_by=actor)
            owed = await filing.owe(session, told) if recorded or revoked else None
        audit(AuditAction.PRINCIPAL_DELETE, AuditOutcome.SUCCESS, subject=actor, resource=user, revoked=revoked)
        await filing.sent(owed)
    return PrincipalDeleted(record=record, revoked=revoked)


@management_router.get("/principals/{principal:path}")
async def read_principal(principal: PrincipalPath, database: DatabaseDep) -> PrincipalRecord:
    """Return the record of an offboarded principal.

    Requires `can_administer_authz` on the estate. Refused with 404 when the principal was never offboarded, and with 400
    when it is malformed.
    """
    key = _principal_key(principal)
    async with database.reading() as session:
        record = await principals.read_record(session, key)
    if record is None:
        raise PrincipalRecordNotFoundError(f"no principal {principal[:128]!r} was offboarded")
    return record
