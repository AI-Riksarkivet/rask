"""Who may grant or revoke what."""

import logging
from collections.abc import Collection
from functools import lru_cache
from typing import Final

from fastapi import Request
from lance_namespace import InvalidInputError, PermissionDeniedError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import authorization, check_recording_outage, require_rung, require_trashed
from catalog.api.authz.objects import resolve_rung, rung_label, rung_on
from catalog.api.authz.request_reads import json_body_or_400
from catalog.api.authz.rungs import TENANT_HELD
from catalog.api.dependencies import Resolver
from catalog.core.identifiers import is_spelled_as_a_uuid
from catalog.core.not_found import RoleNotFoundError
from lakehouse.governed import fga_ids, fga_model, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


__all__ = [
    "DECLARE_GRANTS",
    "admit_the_declaring_identity",
    "admitted_as_declaring",
    "authorize_grant",
    "authorize_revoke",
    "declares_grants",
    "grant_actions",
    "projects_of_role",
    "recorded_grantee",
    "refuse_a_cross_tenant_role_grant",
    "refuse_a_role_of_another_project",
    "refuse_a_subject_the_model_does_not_name",
    "refuse_self_elevation",
    "require_grant_authority",
    "require_revoke_authority",
]


log = logging.getLogger(__name__)

#: The kinds of object git declares grants on.
DECLARED_ON: Final = frozenset({"project", "warehouse", "namespace"})
#: What the declaring identity holds on the estate root, in place of each object's own grant rungs.
DECLARE_GRANTS: Final = "can_declare_grants"
#: The most characters an audit record keeps of a grantee that names nobody.
_RECORDED_CHARS: Final = 200


@lru_cache
def grant_actions(fga_type: str) -> frozenset[str]:
    """Every `can_grant_*` the loaded model defines on `fga_type`.

    OpenFGA refuses a check of a relation the model lacks, which a gate would answer as a 503.
    """
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type:
            return frozenset(r for r in (td.get("relations") or {}) if r.startswith("can_grant_"))
    return frozenset()


@lru_cache
def _holding_relation(fga_type: str, rung: str) -> str:
    """The relation that says whether a subject holds `rung` on an object of `fga_type`.

    That is its `_effective` twin, which adds what implies the rung and what is inherited; the bare name holds only what
    was granted on the object. A rung with no twin is asked under its own name.
    """
    twin = f"{rung}_effective"
    for td in fga_model.load_model()["type_definitions"]:
        if td["type"] == fga_type and twin in (td.get("relations") or {}):
            return twin
    return rung


def _is_a_tenants(context: AuthzContext, fga_type: str, segments: list[str]) -> bool:
    """Whether `segments` name a project, a tenant's warehouse or a namespace in one: what git declares grants on.

    The estate's own warehouse and every name in it are the catalog's to grant on. A one-segment namespace name is a
    warehouse, which the namespace endpoint would reach without holding its row.
    """
    if fga_type not in DECLARED_ON:
        return False
    if fga_type == "project":
        return True
    return segments[:1] != [context.settings.estate_warehouse] and (fga_type == "warehouse" or len(segments) > 1)


async def declares_grants(context: AuthzContext, fga_type: str, segments: list[str]) -> bool:
    """Whether the caller acts on the `fga_type` named `segments` as the identity that applies git's declaration.

    It holds `can_declare_grants` on the estate root. A grant it makes is recorded as git's, and its revoke takes back
    only what was recorded. False for everybody where authorization is off.

    Raises:
        ServiceUnavailableError: FGA is on and unwired, or OpenFGA could not decide.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    if not _is_a_tenants(context, fga_type, segments) or (authz := authorization(context)) is None:
        return False
    return await check_recording_outage(authz.client, user=authz.subject, relation=DECLARE_GRANTS, obj=context.settings.fga_root_object)


#: Where a request keeps whether its gate admitted the caller as the declaring identity.
_ADMITTED_AS_DECLARING: Final = "admitted_as_declaring"


async def admitted_as_declaring(request: Request) -> bool:
    """Whether this request's gate admitted its caller as the declaring identity.

    Handlers read this and do not ask OpenFGA again: a second answer could differ from the one the gate admitted on.
    """
    return getattr(request.state, _ADMITTED_AS_DECLARING, False) is True


async def admit_the_declaring_identity(request: Request, context: AuthzContext, *, fga_type: str, segments: list[str]) -> bool:
    """Whether the caller is the declaring identity: audited when it is, and kept on the request either way.

    Anybody else is still to be judged by the object's own rung.

    Raises:
        ServiceUnavailableError: FGA is on and unwired, or OpenFGA could not decide.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    admitted = await declares_grants(context, fga_type, segments)
    setattr(request.state, _ADMITTED_AS_DECLARING, admitted)
    if not admitted:
        return False
    audit(
        AuditAction.AUTHZ,
        AuditOutcome.ALLOW,
        relation=DECLARE_GRANTS,
        subject=caller_subject(context.token),
        resource=context.settings.fga_root_object,
    )
    return True


async def authorize_grant(
    request: Request,
    client: OpenFgaClient,
    resolver: Resolver,
    *,
    context: AuthzContext,
    user: str,
    fga_type: str,
    segments: list[str],
) -> None:
    """Authorize a grant by the rung its body names (`can_grant_<relation>`), and refuse one that raises the caller's own access.

    A grant made here has no time limit, so both questions are asked past every time box: a rung held for a while must not
    be handed on for good. The declaring identity is held to the second question too.

    Raises:
        InvalidInputError: The body is not JSON, not an object, or names no relation as a string, refused before any
            permission is asked. Or the relation cannot name the grantee, refused to a caller who may grant it.
        PermissionDeniedError: The relation is no grantable rung on the type, or the caller may not grant it.
    """
    relation, grantee = await _grantable_rung(request, fga_type)
    rung = rung_on(f"can_grant_{relation}", fga_type, segments)
    if await admit_the_declaring_identity(request, context, fga_type=fga_type, segments=segments):
        # The endpoint answers a name that holds no object.
        if (obj := await resolve_rung(resolver, rung)) is None:
            return
    else:
        obj = await require_rung(client, resolver, user=user, rung=rung, context=fga_reads.PAST_EVERY_BOX, grantee=recorded_grantee(grantee))
    if isinstance(grantee, str) and grantee:
        refuse_a_subject_the_model_does_not_name(fga_ids.grantee_object(grantee), fga_type=fga_type, relation=relation)
    await refuse_self_elevation(client, user=user, grantee=grantee, relation=relation, obj=obj)


async def authorize_revoke(
    request: Request,
    client: OpenFgaClient,
    resolver: Resolver,
    *,
    context: AuthzContext,
    user: str,
    fga_type: str,
    segments: list[str],
) -> None:
    """Authorize a revoke on `can_revoke_grant`, whatever rung the body names, or for the declaring identity.

    The rung's own `can_grant_*` would admit a holder of `pass_grants`, who could then take away the owner's grants.

    A dropped object keeps its grants for its undrop, so a revoke reaches it too, and each object the name may mean is
    asked. The declaring identity is admitted to every one dropped under the name: a declaration names no uuid.

    Raises:
        InvalidInputError: The body is not JSON, not an object, or names no relation as a string.
        PermissionDeniedError: The relation is no grantable rung on the type, or the caller may not revoke it.
    """
    _, grantee = await _grantable_rung(request, fga_type)
    rung = rung_on("can_revoke_grant", fga_type, segments)
    if await admit_the_declaring_identity(request, context, fga_type=fga_type, segments=segments):
        if not isinstance(rung.on, str):
            resolver.admit_trashed(rung.on.kind, segments, await resolver.trashed(rung.on.kind, segments))
        return
    dropped = await resolver.dropped_to_revoke_on(fga_type, segments)
    of = recorded_grantee(grantee)
    if dropped and not isinstance(rung.on, str):
        await require_trashed(client, resolver, user=user, relation=rung.relation, named=rung.on, label=rung_label(rung), trashed=dropped, grantee=of)
        return
    await require_rung(client, resolver, user=user, rung=rung, grantee=of)


def recorded_grantee(grantee: object) -> str:
    """The grantee a request names, for the audit record of its decision, spelled as a tuple spells it.

    The decision is made before the value is judged, so one that names nobody is recorded as it was sent, cut short, and one
    that is no string by its type.
    """
    if not isinstance(grantee, str):
        return type(grantee).__name__
    try:
        return fga_ids.grantee_object(grantee)
    except InvalidInputError:
        return grantee[:_RECORDED_CHARS]


async def _grantable_rung(request: Request, fga_type: str) -> tuple[str, object]:
    """The rung and the grantee the body of a grant or a revoke names, the grantee as it was sent.

    Raises:
        InvalidInputError: The body is not JSON, not an object, or names no relation as a string.
        PermissionDeniedError: The model grants no such rung on `fga_type`.
    """
    body = await json_body_or_400(request)
    if not isinstance(body, dict):
        raise InvalidInputError("malformed access request body")
    relation = body.get("relation")
    if not isinstance(relation, str) or not relation:
        raise InvalidInputError("malformed access request body: 'relation' must be a string")
    if f"can_grant_{relation}" not in grant_actions(fga_type):
        raise PermissionDeniedError(f"{relation!r} is not a grantable rung on {fga_type}")
    return relation, body.get("user")


async def require_grant_authority(
    request: Request,
    context: AuthzContext,
    *,
    resolver: Resolver,
    fga_type: str,
    segments: list[str],
) -> None:
    """Ask `authorize_grant` for a route the router's guard leaves to its handler; allows where authorization is off.

    Raises:
        InvalidInputError: The body is not JSON, not an object, or names no relation as a string.
        PermissionDeniedError: The relation is no grantable rung on the type, or the caller may not grant it.
        ServiceUnavailableError: Authorization is on and unwired, or OpenFGA could not decide.
        UnauthenticatedError: Authorization is on and nobody is signed in.
    """
    if (authz := authorization(context)) is None:
        return
    await authorize_grant(request, authz.client, resolver, context=context, user=authz.subject, fga_type=fga_type, segments=segments)


async def require_revoke_authority(
    request: Request,
    context: AuthzContext,
    *,
    resolver: Resolver,
    fga_type: str,
    segments: list[str],
) -> None:
    """Ask `authorize_revoke` as `require_grant_authority` asks `authorize_grant`, with the same refusals."""
    if (authz := authorization(context)) is None:
        return
    await authorize_revoke(request, authz.client, resolver, context=context, user=authz.subject, fga_type=fga_type, segments=segments)


async def refuse_self_elevation(client: OpenFgaClient, *, user: str, grantee: object, relation: str, obj: str) -> None:
    """Refuse a grant that would give the caller a rung it does not hold for good, by name or through a role it is in.

    Whoever administers grants could otherwise give itself the data. OpenFGA cannot express "the grantee is not the
    caller", so the rule is asked here, after the `can_grant_*` check. The grantee must be resolved as the code that writes
    the tuple resolves it (`fga_ids.grantee_object`), or this would judge another grant than the one made.

    Raises:
        PermissionDeniedError: The caller is the grantee and does not hold the rung for good.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    if not isinstance(grantee, str) or not grantee:
        return  # The endpoint's own validation refuses it.
    subject = fga_ids.user_object(user)
    resolved = fga_ids.grantee_object(grantee)
    if resolved != subject:
        if "#" not in resolved:
            return
        userset_object, _, userset_relation = resolved.partition("#")
        try:
            inside = await fga_reads.check_fga_user(client, fga_user=subject, relation=userset_relation, obj=userset_object)
        except ServiceUnavailableError:
            audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation="can_grant_self", subject=user, resource=obj, reason="authz_unavailable")
            raise
        if not inside:
            return
    # The caller is the grantee.
    holding = _holding_relation(obj.partition(":")[0], relation)
    try:
        already = await fga_reads.check_fga_user(client, fga_user=subject, relation=holding, obj=obj, context=fga_reads.PAST_EVERY_BOX)
    except ServiceUnavailableError:
        audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation="can_grant_self", subject=user, resource=obj, reason="authz_unavailable")
        raise
    if already:
        return
    audit(AuditAction.AUTHZ, AuditOutcome.DENY, relation="can_grant_self", subject=user, resource=obj, grantee=resolved, granted_relation=relation)
    log.info("self_elevation_refused", extra={"relation": relation, "object": obj})
    raise PermissionDeniedError(f"a grant may not raise your own access: you do not hold {relation} on {obj} for good")


def refuse_a_subject_the_model_does_not_name(grantee: str, *, fga_type: str, relation: str, condition: str | None = None) -> None:
    """Refuse a tuple whose subject the model does not let the relation name. `decider`, for one, names a user and never a role.

    OpenFGA refuses such a tuple itself, and refuses a question about a userset its model does not define; both refusals
    read as an outage. So ask this first.

    Raises:
        InvalidInputError: It names the subjects the relation takes.
    """
    if fga_model.admits(fga_type, relation, grantee, condition=condition):
        return
    held = f"{relation!r} on {fga_type}" + (f" with {condition}" if condition else "")
    admitted = ", ".join(sorted(fga_model.type_restrictions(fga_type, relation)))
    raise InvalidInputError(f"{held} cannot name {grantee}: the model lets it name {admitted}")


async def projects_of_role(client: OpenFgaClient, resolver: Resolver, role_id: str) -> frozenset[str]:
    """The projects whose managers fill a role: the one its row names, and any a `project` edge names.

    The edge alone would not do, since the estate's tuple editor can delete it. Empty for an estate-wide role, which has a
    name and no row.

    Raises:
        RoleNotFoundError: The id is a uuid and no role has it.
        ServiceUnavailableError: OpenFGA or the catalog's database did not answer.
    """
    recorded = await resolver.role_project(role_id) if is_spelled_as_a_uuid(role_id) else None
    if recorded is None and is_spelled_as_a_uuid(role_id):
        raise RoleNotFoundError(f"role not found: {role_id}")
    edges = {
        tup.user.removeprefix("project:")
        for tup in await fga_reads.read_object_tuples(client, f"role:{role_id}")
        if tup.relation == "project" and tup.user.startswith("project:")
    }
    return frozenset(edges if recorded is None else edges | {recorded})


async def refuse_a_cross_tenant_role_grant(client: OpenFgaClient, grantee: str, *, fga_type: str, segments: list[str], resolver: Resolver) -> None:
    """Refuse a grant to a project's role on an object of another project, or of none.

    Raises:
        InvalidInputError: The role belongs to another project than the object, or no role has its uuid.
    """
    if not grantee.startswith("role:") or fga_type not in TENANT_HELD or not segments:
        return
    held_by = segments[0] if fga_type == "project" else await resolver.project_of(segments[0])
    await refuse_a_role_of_another_project(client, resolver, grantee, named=segments[0], held_by=frozenset({held_by}))


async def refuse_a_role_of_another_project(
    client: OpenFgaClient, resolver: Resolver, grantee: str, *, named: str, held_by: Collection[str | None], instead: str = ""
) -> None:
    """Refuse a grant to a project's role on what other projects, or none, hold.

    OpenFGA would honour such a tuple, and the role's own managers would then decide who has the access. An estate-wide
    role, which no project's managers fill, may be granted anywhere. `held_by` holds the projects `named` belongs to, or
    `None` where it belongs to none. `instead` ends the refusal with what the caller can do in its place.

    Raises:
        InvalidInputError: The role belongs to another project than the object, or no role has its uuid.
    """
    role_id = grantee.partition("#")[0].removeprefix("role:")
    try:
        filled_by = await projects_of_role(client, resolver, role_id)
    except RoleNotFoundError as exc:
        raise InvalidInputError(f"{grantee!r} names no role: none has the id {role_id!r}") from exc
    if not filled_by or filled_by == set(held_by):
        return
    holders = ", ".join(sorted("no project" if project is None else f"project {project!r}" for project in held_by))
    raise InvalidInputError(f"{grantee!r} belongs to project {min(filled_by)!r} and cannot be granted on {named!r}, which belongs to {holders}{instead}")
