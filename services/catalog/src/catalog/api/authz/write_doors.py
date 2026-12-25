"""What the API asks the write judge: which write a request makes, the run it names, and the credential it may be given."""

import logging
from collections.abc import Sequence
from functools import partial
from typing import Literal

from fastapi import Request
from lance_namespace import (
    InternalError,
    InvalidInputError,
    LanceNamespace,
    NamespaceNotFoundError,
    PermissionDeniedError,
    TableNotFoundError,
)
from openfga_sdk import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import authorization, check_both_recording_outage, check_recording_outage, require_rung
from catalog.api.authz.objects import rung_label, rung_on
from catalog.api.authz.request_reads import json_body_or_none, rename_landing
from catalog.api.authz.rungs import (
    CLASSIFY_RELATION,
    CLASSIFYING_DOOR,
    CREATE_ON_PARENT_SUFFIXES,
    FGA_TYPE,
    GRANT_SUFFIXES,
    JUDGED_RESOURCES,
    READ_RELATIONS,
    UNIDENTIFIED_TABLE_ESTATE_VERB,
    UNIDENTIFIED_TABLE_RUNG,
    VEND_TIER_RUNGS,
    action_relation,
    create_parent_rung,
    register_warehouse_rung,
    rename_landing_rung,
    rename_relation,
    resource_for,
    route_suffix,
)
from catalog.api.dependencies import Resolver
from catalog.api.route_path import route_path
from catalog.core import run_context, vending, write_judge
from catalog.core.identifiers import parse_identifier
from catalog.services import object_uuids
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.naming import PLATFORM_PREFIX


__all__ = [
    "declared_inputs",
    "judge_staged_run",
    "judge_write",
    "require_declared_inputs",
    "spec_vend_tier",
    "write_door",
]


log = logging.getLogger(__name__)


def _classifies_only(body: object) -> bool:
    """Whether an `update_field_metadata` body changes governance keys (`rask.*`) and nothing else.

    A `replace` never does, since it drops every key it does not name. False for a malformed body, which the endpoint
    refuses.
    """
    updates = body.get("updates") if isinstance(body, dict) else None
    if not isinstance(updates, list) or not updates:
        return False
    for update in updates:
        if not isinstance(update, dict) or update.get("replace"):
            return False
        if not _names_only_governance_keys(update.get("metadata")):
            return False
    return True


def _names_only_governance_keys(metadata: object) -> bool:
    """Whether `metadata` is a map naming at least one key, every one of them a governance key (`rask.*`)."""
    return isinstance(metadata, dict) and bool(metadata) and all(isinstance(key, str) and key.startswith(PLATFORM_PREFIX) for key in metadata)


async def write_door(request: Request) -> write_judge.Write | None:
    """The write this request is about to make, or `None` where the guard decides without the write judge.

    Every route on a table or a materialized view that does not only read is a write, but for grants and revokes.
    """
    path = route_path(request.scope)
    object_id = request.path_params.get("id")
    resource = resource_for(path)
    if object_id is None or resource not in JUDGED_RESOURCES:
        return None
    suffix = route_suffix(path, resource, object_id)
    segments = parse_identifier(object_id)
    if not segments or suffix in GRANT_SUFFIXES:
        return None
    fga_type = FGA_TYPE[resource]
    obj = fga_ids.addressed_object(fga_type, segments)
    run = run_context.from_headers(request.headers) if suffix in write_judge.STAMPING_DOORS else None
    if suffix in CREATE_ON_PARENT_SUFFIXES.get(resource, frozenset()):
        return write_judge.Write(
            op=suffix,
            obj=obj,
            rung=create_parent_rung(resource, segments, suffix=suffix),
            table=tuple(segments),
            run=run,
            also=register_warehouse_rung(segments) if suffix == "register" else None,
        )
    if suffix == "credentials":
        # A credential that can write storage is judged as the write it makes possible.
        tier = vending.requested_tier(request.query_params)
        writing = VEND_TIER_RUNGS.get(tier) if tier is not None else None
        if writing is None:
            return None
        return write_judge.Write(op=suffix, obj=obj, rung=rung_on(writing, fga_type, segments), table=tuple(segments))
    try:
        relation = action_relation(fga_type, suffix, method=request.method)
    except InternalError:
        return None
    if relation in READ_RELATIONS:
        return None
    if fga_type == "table" and suffix == CLASSIFYING_DOOR and _classifies_only(await json_body_or_none(request)):
        relation = CLASSIFY_RELATION
    if suffix == "rename":
        destination = await rename_landing(request, segments)
        return write_judge.Write(
            op=suffix,
            obj=obj,
            rung=rung_on(rename_relation(segments, destination), fga_type, segments, suffix=suffix),
            table=destination,
            moved_from=tuple(segments),
            also=rename_landing_rung(segments, destination),
        )
    return write_judge.Write(op=suffix, obj=obj, rung=rung_on(relation, fga_type, segments, suffix=suffix), table=tuple(segments), run=run)


async def require_declared_inputs(run: run_context.RunContext, context: AuthzContext, *, resolver: Resolver) -> dict[str, run_context.RunInput]:
    """Each input `run` declares, keyed by the uuid of the table it names now, refused unless the caller may read it.

    A name that holds no table is refused in the same words, so the refusal does not tell which tables exist.

    Raises:
        InvalidInputError: An input names no table, or one the caller does not hold `can_read_data` on.
        ServiceUnavailableError: FGA is on and unwired, or OpenFGA did not answer.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    check = _rung_check(context, resolver=resolver)
    if check is not None:
        for entry in run.inputs:
            try:
                await check(write_judge.Rung(relation="can_read_data", on=write_judge.Named(kind="table", segments=tuple(entry.table))))
            except (PermissionDeniedError, TableNotFoundError, object_uuids.UnidentifiedObjectError) as exc:
                raise _unreadable_input(entry) from exc
    return await declared_inputs(resolver, run)


async def declared_inputs(resolver: Resolver, run: run_context.RunContext | None) -> dict[str, run_context.RunInput]:
    """Each input `run` declares, keyed by the uuid of the table it names; none for no run.

    It asks no permission: call it after `require_declared_inputs` has, with the same `resolver`, so that the uuids are the
    authorized ones.

    Raises:
        InvalidInputError: An input names no table, or one no uuid identifies.
    """
    declared: dict[str, run_context.RunInput] = {}
    for entry in run.inputs if run is not None else ():
        try:
            resolved = await resolver.table(list(entry.table))
            if resolved.location is None:
                raise _unreadable_input(entry)
            declared.setdefault(resolved.require_uuid(), entry)
        except (PermissionDeniedError, NamespaceNotFoundError, TableNotFoundError, object_uuids.UnidentifiedObjectError) as exc:
            raise _unreadable_input(entry) from exc
    return declared


def _unreadable_input(entry: run_context.RunInput) -> InvalidInputError:
    return InvalidInputError(
        f"commit refused: the input {fga_ids.canonical_object_id(entry.table)!r} its run declares ({run_context.INPUTS_PROPERTY}) names no table "
        "the committer may read (can_read_data); a run declares each table it read, by its name now"
    )


def _rung_check(context: AuthzContext, *, resolver: Resolver) -> write_judge.RungCheck | None:
    """How the write judge asks a rung, or `None` with FGA off, when every rung allows.

    Raises:
        ServiceUnavailableError: FGA is on and unwired.
        UnauthenticatedError: FGA is on and nobody is signed in.
    """
    if (authz := authorization(context)) is None:
        return None

    async def check(rung: write_judge.Rung) -> None:
        try:
            await require_rung(authz.client, resolver, user=authz.subject, rung=rung)
        except object_uuids.UnidentifiedObjectError:
            # Only a deregister may act on a table no uuid identifies.
            if rung.relation != UNIDENTIFIED_TABLE_RUNG:
                raise
            await _require_estate_admin_for_unidentified(authz.client, user=authz.subject, root=context.settings.fga_root_object, rung=rung)

    return check


async def _require_estate_admin_for_unidentified(client: OpenFgaClient, *, user: str, root: str, rung: write_judge.Rung) -> None:
    """Refuse anybody but the estate admin the deregister of a table no uuid identifies.

    Grants are held by uuid, so such a table holds none. The refusal names the permission every other table's deregister
    asks. That a table is there is no secret: any other request on it is answered with the table's state.

    Raises:
        PermissionDeniedError: The caller is not the estate admin.
        ServiceUnavailableError: OpenFGA did not answer.
    """
    label = rung_label(rung)
    allowed = await check_recording_outage(client, user=user, relation=UNIDENTIFIED_TABLE_ESTATE_VERB, obj=root, resource=label, decided_on=root)
    audit(
        AuditAction.AUTHZ,
        AuditOutcome.ALLOW if allowed else AuditOutcome.DENY,
        relation=UNIDENTIFIED_TABLE_ESTATE_VERB,
        subject=user,
        resource=label,
        decided_on=root,
        reason="unidentified_table",
    )
    if not allowed:
        log.info("access_denied", extra={"relation": rung.relation, "object": label})
        raise PermissionDeniedError(f"{rung.relation} required on {label}")


async def judge_write(context: AuthzContext, *, resolver: Resolver, write: write_judge.Write) -> None:
    """Have the write judge admit or refuse `write`: its rung, and the run its namespaces may require.

    Raises:
        PermissionDeniedError: The caller does not hold the write's rung, or the warehouse is deactivated.
        TableNotFoundError: As in `refuse_as_absent`.
        NamespaceNotFoundError: As in `refuse_as_absent`.
        InvalidInputError: The run rule refuses the write.
    """
    await write_judge.judge(
        write,
        caller=caller_subject(context.token),
        check=_rung_check(context, resolver=resolver),
        inputs=partial(require_declared_inputs, context=context, resolver=resolver),
        properties=resolver.namespace_properties,
        admits=partial(resolver.require_active_warehouse, write.table[0]),
    )


async def judge_staged_run(
    context: AuthzContext,
    *,
    resolver: Resolver,
    ns: LanceNamespace,
    segments: Sequence[str],
    run: run_context.RunContext | None,
    adds_data: bool,
) -> dict[str, run_context.RunInput]:
    """Judge the run a client's own staged commit names, and return its inputs, each keyed by the table's uuid.

    Only a commit that adds data must name a run, and only under a namespace that requires one. The inputs of a run that
    is named are judged either way.

    Raises:
        InvalidInputError: The table lies under a namespace that requires a run and the commit names no run or no input,
            or an input names no table the committer may read.
    """
    required = await write_judge.requires_run(partial(resolver.namespace_properties, ns=ns), segments[:-1]) if adds_data and len(segments) > 1 else False
    names = f"the staged manifest's transaction properties {run_context.RUN_ID_PROPERTY} and {run_context.INPUTS_PROPERTY}"
    declared: dict[str, run_context.RunInput] = {}

    async def inputs(named: run_context.RunContext) -> None:
        declared.update(await require_declared_inputs(named, context, resolver=resolver))

    # `judge_run` writes no audit record, as `write_judge.judge` does.
    judged = {
        "subject": caller_subject(context.token),
        "resource": fga_ids.addressed_object("table", list(segments)),
        "op": "version_create",
        "requires_run": str(required).lower(),
    }
    try:
        await write_judge.judge_run(run, required=required, inputs=inputs, names=names)
    except InvalidInputError:
        audit(AuditAction.WRITE_JUDGE, AuditOutcome.DENY, **judged)
        raise
    audit(AuditAction.WRITE_JUDGE, AuditOutcome.ALLOW, **judged)
    return declared


async def _granted_vend_tier(client: OpenFgaClient, resolver: Resolver, *, subject: str, obj: str) -> Literal["read", "write"] | None:
    """The credential tier `subject`'s rungs on `obj` open, each rung that decided it audited.

    The router asks a describe's right to write beside its own question; a declare's table is new, so it is asked here.
    """
    writing = VEND_TIER_RUNGS["write"]
    writes = resolver.answered(writing, obj)
    if writes is None:
        writes = await check_recording_outage(client, user=subject, relation=writing, obj=obj)
    if writes:
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=writing, subject=subject, resource=obj)
        return "write"
    reads, maintains = await check_both_recording_outage(client, user=subject, relations=("can_read_data", "can_maintain"), obj=obj)
    if not reads:
        return None
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_read_data", subject=subject, resource=obj)
    if not maintains:
        return "read"
    audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_maintain", subject=subject, resource=obj)
    return "write"


async def spec_vend_tier(
    context: AuthzContext, *, resolver: Resolver, ns: LanceNamespace, segments: Sequence[str], table_uuid: str, door: str
) -> Literal["read", "write"] | None:
    """The highest credential tier `describe` and `declare` give the caller on a table, or `None` for no credential.

    `can_write_data` opens the write tier. So does `can_read_data` with `can_maintain`, since a compaction job writes the
    files it then commits; such a credential can overwrite a committed data file, as a writer's can. `can_read_data` alone
    opens the read tier. While the catalog is read-only, the read tier is the highest, because a write credential would
    write to storage past the catalog. With FGA off the caller gets the write tier.

    A relation the caller lacks is not audited here: it only lowers the tier. Where `None` refuses the request, the caller of
    this function audits the denial. An OpenFGA outage is recorded.

    Args:
        context: The request's authorization context.
        resolver: The request's name resolver.
        ns: The connection the endpoint resolved for the table.
        segments: The table's name.
        table_uuid: The table's uuid, which its grants are held by.
        door: The operation named in the write judge's record.

    Raises:
        ServiceUnavailableError: FGA is on and unwired, or OpenFGA did not answer.
        UnauthenticatedError: FGA is on and nobody is signed in.
        PermissionDeniedError: The table's warehouse is deactivated.
    """
    obj = fga_ids.table_object(table_uuid)
    if (authorized := authorization(context)) is not None:
        granted = await _granted_vend_tier(authorized.client, resolver, subject=authorized.subject, obj=obj)
        if granted != "write":
            return granted
    if context.settings.maintenance_read_only:
        return "read"

    write = write_judge.Write(op=door, obj=fga_ids.addressed_object("table", list(segments)), rung=None, table=tuple(segments))
    await write_judge.judge(
        write,
        caller=caller_subject(context.token),
        check=None,
        inputs=_names_no_run,
        properties=partial(resolver.namespace_properties, ns=ns),
        admits=partial(resolver.require_active_warehouse, segments[0]),
    )
    return "write"


async def _names_no_run(run: run_context.RunContext) -> None:
    """The inputs check of a write that names no run, which the judge must never ask."""
    raise InternalError(f"a vend names no run, yet the write judge asked for the inputs of run {run.run_id!r}")
