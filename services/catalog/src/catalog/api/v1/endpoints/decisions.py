"""The endpoints that answer authorization questions for a service that writes no grants.

An OpenFGA token can write any tuple, so such a service holds none and asks here. Every call is audited once with what was
asked and answered, because the question itself reads the authorization graph.
"""

import logging
from typing import Annotated, Final

from fastapi import APIRouter, Depends
from lance_namespace import InvalidInputError, PermissionDeniedError, ServiceUnavailableError, UnauthenticatedError
from openfga_sdk import OpenFgaClient

from catalog.api.authz import decisions, door_gates
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import FgaClientDep, Resolver, ResolverDep, SettingsDep
from catalog.api.security import Caller, CurrentToken
from catalog.core.identifiers import parse_identifier, require_names
from catalog.services.object_uuids import UnidentifiedObjectError
from lakehouse.governed import fga_ids, fga_model, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.decider import (
    DECISIONS_PREFIX,
    DecisionCheck,
    DecisionCheckResult,
    DecisionListUsers,
    DecisionListUsersResult,
    TableDecision,
)
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.settings import FgaSettings


log = logging.getLogger(__name__)


#: What the caller must hold on the estate root, or on each object it asks about, to be answered.
_SCOPE: Final = "can_decide_access"

#: The permissions of these endpoints themselves, refused in a question: they tell which services may decide.
_DECISION_PERMISSIONS: Final = frozenset({_SCOPE, "can_grant_decider", "can_expand_members"})

#: The relations a check may name besides the `can_*` permissions. Any other role would let a caller read who was granted what.
_DECIDABLE_ROLES: Final = frozenset({"member"})

#: The usersets that may be expanded to the people in them.
_EXPANDABLE_USERSETS: Final = frozenset({("role", "assignee"), ("project", "member")})


def _is_decidable(relation: str) -> bool:
    return (relation.startswith("can_") and relation not in _DECISION_PERMISSIONS) or relation in _DECIDABLE_ROLES


management_router = APIRouter(prefix=DECISIONS_PREFIX, tags=["decisions"])


async def require_a_caller(context: AuthzContextDep) -> Caller:
    """The signed-in caller; refused with 406 when authorization is off, 503 when it is unreachable, 401 when nobody is signed in."""
    decisions.require_fga(context.settings, context.client, feature="authorization decisions")
    if context.token is None:
        raise UnauthenticatedError("authentication required")
    return context.token


SignedInCaller = Annotated[Caller, Depends(require_a_caller)]


async def _require(context: AuthzContext, *, permission: str) -> None:
    """Refuse a caller that does not hold `permission` on the estate root: 401, 403, 406 or 503."""
    await require_a_caller(context)
    await door_gates.require_relation(context, relation=permission, obj=context.settings.fga_root_object)


async def require_can_expand_members(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_expand_members` on the estate root."""
    await _require(context, permission="can_expand_members")


async def _wired_client(client: FgaClientDep) -> OpenFgaClient:
    """The OpenFGA client, typed as present."""
    return decisions.require_wired(client)


WiredFgaClient = Annotated[OpenFgaClient, Depends(_wired_client)]


def _relations_of(obj: str) -> frozenset[str]:
    """Every relation the model defines on the object's type, none for a type it does not define."""
    obj_type = obj.partition(":")[0]
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == obj_type:
            return frozenset(td.get("relations") or {})
    return frozenset()


def _table_segments(name: str) -> list[str] | None:
    """The segments of `name`, or `None` where it is no table identifier."""
    segments = parse_identifier(name)
    try:
        require_names(segments)
    except InvalidInputError:
        return None
    return segments if len(segments) > 1 else None


async def _named_tables(resolver: Resolver, names: list[str]) -> dict[str, tuple[str, str | None]]:
    """The uuids of the table the catalog records under each of `names` and of its namespace, without the names on which no grant can be decided.

    Those are a name that is no table identifier or that the catalog records no table under, a table in a deactivated
    warehouse, and one with no uuid.
    """
    named = {name: segments for name in names if (segments := _table_segments(name)) is not None}
    await resolver.read_settled_tables(named.values())
    return {name: uuids for name, segments in named.items() if (uuids := await _named_table(resolver, name, segments)) is not None}


async def _named_table(resolver: Resolver, name: str, segments: list[str]) -> tuple[str, str | None] | None:
    try:
        await resolver.require_active_warehouse(segments[0])
        table = await resolver.table_uuid(segments)
        return None if table is None else (table, await resolver.namespace_uuid(segments[:-1]))
    except InvalidInputError, PermissionDeniedError:
        return None
    except UnidentifiedObjectError:
        log.error("decision_left_out_unidentified_object", extra={"table": name})
        return None


def _refused(caller: str, reason: str, **asked: str) -> InvalidInputError:
    """The 400 for a question that is not answered, after auditing what was asked."""
    audit(AuditAction.AUTHZ_DECISION, AuditOutcome.FAILURE, subject=caller, reason="question_refused", **asked)
    return InvalidInputError(reason)


async def _in_scope(client: OpenFgaClient, settings: FgaSettings, *, caller: Caller, objects: list[str]) -> frozenset[str]:
    """The objects the caller may be answered about: every one for a caller holding the scope on the estate root."""
    if not objects:
        return frozenset()
    if await fga_reads.check(client, user=caller.subject, relation=_SCOPE, obj=settings.fga_root_object):
        return frozenset(objects)
    scoped = [o for o in objects if fga_ids.is_object_id(o) and _SCOPE in _relations_of(o)]
    held = await fga_reads.batch_check(client, user=caller.subject, relation=_SCOPE, objects=scoped) if scoped else {}
    return frozenset(o for o in scoped if held.get(o))


def _why_not_asked(body: DecisionCheck) -> str | None:
    """Why the question is refused, or `None` when it may be asked."""
    if not _is_decidable(body.relation):
        return f"{body.relation!r} is not a relation a decision may ask about"
    if undefined := sorted(o for o in body.objects if fga_ids.is_object_id(o) and body.relation not in _relations_of(o)):
        return f"the model defines no {body.relation!r} on {', '.join(undefined[:5])}"
    if body.tables and body.relation not in _relations_of("table:"):
        return f"the model defines no {body.relation!r} on a table"
    try:
        fga_ids.user_object(body.user)
    except InvalidInputError as exc:
        return str(exc)
    return None


@management_router.post("/check")
async def check_decision(
    *, caller: SignedInCaller, client: WiredFgaClient, settings: SettingsDep, resolver: ResolverDep, body: DecisionCheck
) -> DecisionCheckResult:
    """Answer whether a user holds a permission on each of the objects and tables named.

    Any signed-in caller may ask. It is answered about the objects on which it holds `can_decide_access`, or about every
    object when it holds that on the estate. An object outside that scope is answered as not allowed, exactly as one that
    does not exist, and so is a table name that the catalog records no table under or that lies in a deactivated warehouse.
    An allowed table is answered with its uuid and its namespace's.

    An object given by its uuid in `objects` is decided from the grants alone, so a table in the trash or in a deactivated
    warehouse can be answered as allowed. Asked about by name in `tables`, such a table is answered as not allowed, whatever
    the `relation`.

    `relation` is a `can_*` permission or `member`. Refused with 400 for any other relation, for one the named objects do not
    have, and for a user that is no principal; with 401 when nobody is signed in, 406 when authorization is off, and 503 when
    the permissions or a table's name cannot be read. A refused or failed call answers no part of the question.
    """
    asked = {"grantee": body.user, "relation": body.relation, "objects": ",".join(body.objects), "tables": ",".join(body.tables)}
    subject = caller.subject
    if refusal := _why_not_asked(body):
        raise _refused(subject, refusal, **asked)
    try:
        resolved = await _named_tables(resolver, body.tables)
    except Exception:
        audit(AuditAction.AUTHZ_DECISION, AuditOutcome.FAILURE, subject=subject, reason="resolution_failed", **asked)
        raise
    objects = list(dict.fromkeys([*body.objects, *(fga_ids.table_object(table) for table, _ in resolved.values())]))
    try:
        in_scope = await _in_scope(client, settings, caller=caller, objects=objects)
        decided_on = [o for o in objects if o in in_scope]
        allowed = await fga_reads.batch_check(client, user=body.user, relation=body.relation, objects=decided_on) if decided_on else {}
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ_DECISION, AuditOutcome.FAILURE, subject=subject, reason="authz_unavailable", **asked)
        raise
    decided = {name: TableDecision(allowed=False) for name in body.tables}
    decided |= {
        name: TableDecision(allowed=True, table_uuid=table, namespace_uuid=namespace)
        for name, (table, namespace) in resolved.items()
        if allowed.get(fga_ids.table_object(table))
    }
    granted = [*(o for o in body.objects if allowed.get(o)), *(name for name, decision in decided.items() if decision.allowed)]
    outside = ",".join(o for o in objects if o not in in_scope)
    audit(AuditAction.AUTHZ_DECISION, AuditOutcome.SUCCESS, subject=subject, allowed=",".join(granted), outside_scope=outside, **asked)
    return DecisionCheckResult(allowed={o: allowed.get(o, False) for o in body.objects}, tables=decided)


@management_router.post("/list-users", dependencies=[Depends(require_can_expand_members)])
async def list_decision_users(*, client: WiredFgaClient, settings: SettingsDep, token: CurrentToken, body: DecisionListUsers) -> DecisionListUsersResult:
    """List the people in a role or a project.

    Requires `can_expand_members` on the estate. The object is `role:<id>` with the relation `assignee`, or `project:<id>`
    with the relation `member`; anything else is refused with 400. `truncated` is true when the answer may be missing people.
    Refused with 403 without the permission, 406 when authorization is off, and 503 when the permissions cannot be read.
    """
    caller = caller_subject(token)
    asked = {"resource": body.object, "relation": body.relation}
    obj_type, sep, obj_id = body.object.partition(":")
    if not (sep and obj_id and fga_ids.is_object_id(body.object)) or (obj_type, body.relation) not in _EXPANDABLE_USERSETS:
        raise _refused(caller, f"{body.object}#{body.relation} is not a membership userset a decision may expand", **asked)
    try:
        listing = await fga_reads.list_users(client, relation=body.relation, obj=body.object, deadline_seconds=settings.fga_list_deadline_seconds)
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ_DECISION, AuditOutcome.FAILURE, subject=caller, reason="authz_unavailable", **asked)
        raise
    audit(
        AuditAction.AUTHZ_DECISION,
        AuditOutcome.SUCCESS,
        subject=caller,
        users=",".join(listing.users),
        delivered=len(listing.users),
        truncated=listing.truncated,
        **asked,
    )
    return DecisionListUsersResult(users=listing.users, truncated=listing.truncated)
