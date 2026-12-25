"""The router's guard: whether the caller may use the route, decided before its handler runs.

Each route asks the relation `rungs` declares for it. A route whose path `rungs.resource_for` does not know passes with
no question asked, and its handler must check the caller itself.
"""

import logging

from fastapi import Request
from lance_namespace import InternalError, InvalidInputError, NamespaceNotFoundError, PermissionDeniedError, UnauthenticatedError
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict

from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.authz.decisions import (
    record_undeclared,
    require_audited,
    require_rung,
    require_trashed,
    require_wired,
)
from catalog.api.authz.grant_authority import admit_the_declaring_identity, authorize_grant, authorize_revoke
from catalog.api.authz.objects import resolve_rung, rung_label, rung_on
from catalog.api.authz.request_reads import batch_ids, declines_credentials, json_body_or_400, skips_what_is_absent
from catalog.api.authz.rungs import (
    BATCH_OWNER_OPS,
    BATCH_PATHS,
    CREATE_ON_PARENT_SUFFIXES,
    DECLARED_GRANTS_SUFFIX,
    FGA_TYPE,
    GRANT_SUFFIXES,
    REVOKE_SUFFIX,
    ROOT_READ_SUFFIXES,
    TRANSACTION_SUFFIXES,
    VEND_TIER_RUNGS,
    action_relation,
    create_parent_rung,
    resource_for,
    route_suffix,
    undeclared_door,
)
from catalog.api.authz.write_doors import judge_write, write_door
from catalog.api.dependencies import Resolver, ResolverDep
from catalog.api.route_path import route_path
from catalog.api.security import Caller
from catalog.core import write_judge
from catalog.core.identifiers import parse_identifier, transaction_table
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit


__all__ = [
    "authorize",
    "authorize_batch",
    "authorize_transaction",
]


log = logging.getLogger(__name__)


async def authorize_transaction(client: OpenFgaClient, resolver: Resolver, segments: list[str], *, suffix: str, token: Caller) -> None:
    """Authorize a transaction route on the table its id begins with (`<table id>$<transaction>`).

    `describe` asks `can_get_metadata` and `alter` `can_write_data`. A drop into the trash is described by the dropped
    table's uuid, and is asked on that table's grants, whatever table has the name now.

    Raises:
        InvalidInputError: The id names no table.
        PermissionDeniedError: The caller does not hold the relation on the table.
        TableNotFoundError: As in `refuse_as_absent`.
    """
    table = transaction_table(segments)
    relation = "can_get_metadata" if suffix == "describe" else "can_write_data"
    if suffix == "describe" and (dropped := await resolver.trashed_as_transaction(segments)):
        named = write_judge.Named(kind="table", segments=tuple(table), in_trash=True)
        await require_trashed(
            client, resolver, user=token.subject, relation=relation, named=named, label=fga_ids.canonical_object_id(segments), trashed=dropped
        )
        return
    await require_rung(
        client, resolver, user=token.subject, rung=write_judge.Rung(relation=relation, on=write_judge.Named(kind="table", segments=tuple(table)))
    )


async def authorize_batch(request: Request, client: OpenFgaClient, resolver: Resolver, *, user: str) -> None:
    """Authorize a batch route, whose body names the tables, on every table it names.

    A declare asks `can_create_table` on the table's namespace, a deregister `can_deregister`, and everything else
    `can_write_data` on the table.

    Raises:
        InvalidInputError: The body is not JSON, or not a batch. Refused before any permission is asked.
        PermissionDeniedError: The caller lacks a relation on one of the tables, or a name holds none.
    """
    body = await json_body_or_400(request)
    if not isinstance(body, dict):
        raise InvalidInputError("malformed batch request body")
    entries = body.get("entries")
    operations = body.get("operations")
    if entries is not None and not isinstance(entries, list):
        raise InvalidInputError("malformed batch request body: 'entries' must be a list")
    if operations is not None and not isinstance(operations, list):
        raise InvalidInputError("malformed batch request body: 'operations' must be a list")
    rungs: set[write_judge.Rung] = set()
    for kind, segments in batch_ids(body):
        if kind == "declare_table":
            if (parent := create_parent_rung("table", segments, suffix="declare")) is not None:
                rungs.add(parent)
        elif kind is not None and kind in BATCH_OWNER_OPS:
            rungs.add(rung_on(BATCH_OWNER_OPS[kind], "table", segments))
        else:
            rungs.add(rung_on("can_write_data", "table", segments))

    denied: list[str] = []
    # One round trip per relation: the caller chooses how many tables it names, up to `MOST_TABLES_IN_A_BATCH`.
    for relation in sorted({rung.relation for rung in rungs}):
        asked = sorted((rung for rung in rungs if rung.relation == relation), key=rung_label)
        objects = {rung_label(rung): await resolve_rung(resolver, rung) for rung in asked}
        present = sorted({obj for obj in objects.values() if obj is not None})
        allowed = await fga_reads.batch_check(client, user=user, relation=relation, objects=present) if present else {}
        for label, obj in objects.items():
            granted = obj is not None and allowed.get(obj, False)
            audit(AuditAction.AUTHZ, AuditOutcome.ALLOW if granted else AuditOutcome.DENY, relation=relation, subject=user, resource=obj or label)
            if not granted:
                denied.append(label)
    if denied:
        log.info("access_denied", extra={"objects": sorted(denied)})
        raise PermissionDeniedError(f"permission denied on {', '.join(sorted(denied))}")


async def authorize(request: Request, context: AuthzContextDep, *, resolver: ResolverDep) -> None:
    """Refuse a caller who may not use this route, then every operation but a revoke in a deactivated warehouse.

    The order matters: only a caller the route would otherwise admit is told that the warehouse is deactivated. Access may
    still be taken away in one.

    Raises:
        PermissionDeniedError: The caller may not act here, or the warehouse is deactivated.
        TableNotFoundError: As in `refuse_as_absent`.
        NamespaceNotFoundError: As in `refuse_as_absent`.
    """
    await _decide(request, context, resolver=resolver)
    object_id, path = request.path_params.get("id"), route_path(request.scope)
    # A classification's id is a label, in no warehouse.
    if object_id is None or (resource := resource_for(path)) in (None, "classification"):
        return
    if route_suffix(path, resource, object_id) == REVOKE_SUFFIX:
        return
    if segments := parse_identifier(object_id):
        await resolver.require_active_warehouse(segments[0])


async def _decide(request: Request, context: AuthzContext, *, resolver: Resolver) -> None:
    """Refuse a caller who may not use this route.

    The write judge decides every write of a table or a view, where authorization is off too. OpenFGA decides the rest,
    and allows where authorization is off. The handler reads names through the same `resolver`, so it acts on the object
    that was authorized.
    """
    if (write := await write_door(request)) is not None:
        await judge_write(context, resolver=resolver, write=write)
        return
    if not context.settings.fga_enabled:
        return
    client = require_wired(context.client)
    if context.token is None:
        raise UnauthenticatedError("authentication required")

    # `request.url.path` would cut the path at a decoded '#' or '?' in an id, and so name another route.
    path = route_path(request.scope)
    object_id = request.path_params.get("id")

    if object_id is None:
        if path.rstrip("/") in BATCH_PATHS:
            await authorize_batch(request, client, resolver, user=context.token.subject)
        return

    resource = resource_for(path)
    if resource is None:
        return
    suffix = route_suffix(path, resource, object_id)
    # Parsed as the handlers parse it, so that the object asked about is the one they act on.
    segments = parse_identifier(object_id)
    door = _Addressed(path=path, resource=resource, suffix=suffix, object_id=object_id, segments=segments)
    await _decide_on_id(request, context, resolver, client=client, token=context.token, door=door)


class _Addressed(BaseModel):
    """What a request with an `{id}` addresses: `object_id` is the id as sent, `segments` its parsed parts."""

    model_config = ConfigDict(frozen=True)

    path: str
    resource: str
    suffix: str
    object_id: str
    segments: list[str]


async def _decide_on_id(request: Request, context: AuthzContext, resolver: Resolver, *, client: OpenFgaClient, token: Caller, door: _Addressed) -> None:
    """Refuse a caller who may not use a route with an `{id}`: a create asks the parent, any other route the object."""
    path, resource, suffix, object_id, segments = door.path, door.resource, door.suffix, door.object_id, door.segments
    if suffix in CREATE_ON_PARENT_SUFFIXES.get(resource, frozenset()):
        if (parent := create_parent_rung(resource, segments, suffix=suffix)) is not None:
            await require_rung(client, resolver, user=token.subject, rung=parent)
        return

    if resource == "transaction":
        if suffix not in TRANSACTION_SUFFIXES:
            record_undeclared(path, "transaction", suffix, user=token.subject, obj=fga_ids.addressed_object("transaction", segments))
            raise undeclared_door("transaction", suffix)
        await authorize_transaction(client, resolver, segments, suffix=suffix, token=token)
        return

    # The Lance Namespace spec writes the root namespace as the delimiter alone, which parses to no segments. No OpenFGA
    # object can name it, so its listings open and check each item they return, and every other action is refused: a drop
    # let through here would remove every table.
    if not segments:
        if resource != "namespace":
            raise InvalidInputError(f"{resource} id is empty: {object_id!r} names no {resource}")
        if suffix in ROOT_READ_SUFFIXES:
            return
        raise PermissionDeniedError(f"the root namespace names no object, so {suffix!r} cannot be authorized on it")
    await _decide_on_object(request, context, resolver, client=client, token=token, door=door)


async def _decide_on_object(request: Request, context: AuthzContext, resolver: Resolver, *, client: OpenFgaClient, token: Caller, door: _Addressed) -> None:
    """Refuse a caller who does not hold what the route asks on the object it names."""
    path, fga_type, suffix, segments = door.path, FGA_TYPE[door.resource], door.suffix, door.segments
    if suffix in GRANT_SUFFIXES:
        gate = authorize_revoke if suffix == REVOKE_SUFFIX else authorize_grant
        await gate(request, client, resolver, context=context, user=token.subject, fga_type=fga_type, segments=segments)
        return
    # `action_relation` names relations the classification type does not define, which OpenFGA refuses and a gate answers as
    # a 503.
    if fga_type == "classification":
        obj = fga_ids.addressed_object(fga_type, segments)
        if suffix != "access/my-permissions":
            record_undeclared(path, fga_type, suffix, user=token.subject, obj=obj)
            raise undeclared_door(fga_type, suffix)
        await require_audited(client, user=token.subject, relation="can_get_metadata", obj=obj)
        return
    # The declaring identity holds no rung on a tenant's object; it may read the grants it made there.
    if suffix == DECLARED_GRANTS_SUFFIX and await admit_the_declaring_identity(request, context, fga_type=fga_type, segments=segments):
        return
    try:
        relation = action_relation(fga_type, suffix, method=request.method)
    except InternalError:
        record_undeclared(path, fga_type, suffix, user=token.subject, obj=fga_ids.addressed_object(fga_type, segments))
        raise
    rung = rung_on(relation, fga_type, segments, suffix=suffix)
    skips = fga_type == "namespace" and suffix == "drop" and await skips_what_is_absent(request)
    # A describe that offers a credential asks this next (`write_doors.spec_vend_tier`), so both are asked in one call.
    offers = fga_type == "table" and suffix == "describe" and context.settings.vending_mode != "mode_b" and not await declines_credentials(request)
    beside = VEND_TIER_RUNGS["write"] if offers else None
    try:
        await require_rung(client, resolver, user=token.subject, rung=rung, absent_succeeds=skips, beside=beside)
    except NamespaceNotFoundError:
        if not skips:
            raise
        # The endpoint answers its `Skip` success, under the caller's key, and finds no namespace to drop.
        resolver.hide_namespace(segments)
