"""The permission checks a handler makes itself, where the router's guard asks nothing or only part of what is needed.

Each allows where authorization is off. Where it is on, each raises `ServiceUnavailableError` for an unwired client or an
OpenFGA that does not answer, and `UnauthenticatedError` for a request with no caller.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Final

import lance
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, PermissionDeniedError, ServiceUnavailableError, TableAlreadyExistsError

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.decisions import Right, audit_refusal_of_any, authorization, check_recording_outage, holds_any, refusal_of_absent, refusal_of_any
from catalog.api.authz.rungs import INDEX_UPDATE_RELATION, STAGED_OPERATION_RELATION
from catalog.services import table_claims
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import commits
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


__all__ = [
    "label_copy_judge",
    "refuse_unnameable_labels",
    "require_any_relation",
    "require_can_create_warehouse",
    "require_can_drop_table",
    "require_classifier_to_set_labels",
    "require_may_grant_somewhere",
    "require_relation",
    "require_relation_on_a_path",
    "require_run_rule_authority",
    "require_staged_operation",
]


log = logging.getLogger(__name__)

#: What a caller who may grant holds, on some object of each kind, in the order asked. `can_grant_describer` is the lowest
#: rung to hand out: whoever may grant a higher rung of the ladder may grant that one too.
GRANTING_RUNGS: Final = (
    Right(relation="can_revoke_grant", obj="project"),
    Right(relation="can_grant_describer", obj="warehouse"),
    Right(relation="can_grant_describer", obj="namespace"),
    Right(relation="can_grant_describer", obj="table"),
)

#: OpenFGA takes an object of at most 256 characters, its type included.
_MAX_LABEL_VALUE_LENGTH = 256 - len(fga_ids.addressed_object("classification", ""))
#: The most characters of a caller's text that a refusal repeats.
_ECHOED = 64


async def require_can_drop_table(
    context: AuthzContext,
    *,
    table: ResolvedTable,
) -> None:
    """Refuse a create with `mode=Overwrite` over an existing table to a caller who may not drop that table.

    The guard asked only `can_create_table` on the namespace, and an overwrite replaces the table's schema and rows.

    Raises:
        PermissionDeniedError: The caller does not hold `can_drop` on the table.
    """
    if (authz := authorization(context)) is None:
        return
    await authz.require("can_drop", fga_ids.table_object(table.require_uuid()), label=fga_ids.addressed_object("table", table.segments))


async def require_staged_operation(
    context: AuthzContext,
    *,
    segments: list[str],
    location: str,
    operation: str,
    creates: bool,
    updates_existing_indices: bool,
    database: Database,
) -> None:
    """Refuse a commit a client staged itself, unless the caller holds the rung its operation needs.

    Args:
        context: The request's authorization context.
        segments: The table's name.
        location: Where the table is stored.
        operation: The Lance operation of the staged transaction.
        creates: Whether this is the table's first version. It then asks the writer rung whatever the operation, since
            the guard admits a maintainer too.
        updates_existing_indices: Whether a `CreateIndex` only updates indices the table already has, which a maintainer
            may commit as well as a writer.
        database: The catalog's database.

    Raises:
        InvalidInputError: `operation` may not be committed this way. Raised where authorization is off too.
        PermissionDeniedError: The caller does not hold the rung.
    """
    if operation not in STAGED_OPERATION_RELATION:
        remedy = "; a table's bases are declared when it is created, as CreateTable's data_base and external_blob_base" if operation == "UpdateBases" else ""
        raise InvalidInputError(f"a {operation} cannot be committed through CreateTableVersion{remedy}")
    if creates:
        relation = "can_write_data"
    elif updates_existing_indices and operation == "CreateIndex":
        relation = INDEX_UPDATE_RELATION
    else:
        relation = STAGED_OPERATION_RELATION[operation]
    canonical = fga_ids.canonical_object_id(segments)
    authz = authorization(context)
    if authz is None:
        return
    table_uuid = await run_in_threadpool(table_claims.uuid_at, database, location, segments)
    await authz.require(relation, fga_ids.table_object(table_uuid), label=fga_ids.addressed_object("table", canonical))


async def require_writer_of_declared(context: AuthzContext, *, segments: list[str], location: str, database: Database) -> None:
    """Refuse a create over a table an earlier request declared at `location`, unless the caller may write that table.

    The guard asked only `can_create_table` on the namespace, and the declared table may be somebody else's. Must be
    called before anything is written.

    Raises:
        PermissionDeniedError: The caller may not write the declared table.
    """
    if (authz := authorization(context)) is None:
        return
    table_uuid = await run_in_threadpool(table_claims.uuid_at, database, location, segments)
    await authz.require("can_write_data", fga_ids.table_object(table_uuid), label=fga_ids.addressed_object("table", fga_ids.canonical_object_id(segments)))


async def require_sight_of_kept(context: AuthzContext, *, segments: list[str], location: str, database: Database) -> None:
    """Refuse an `ExistOk` create's answer about the table it kept to a caller who may not describe that table.

    The answer holds the table's location and version. The refusal is the conflict a plain create of the name gets, which
    tells the caller no more than that the name is taken.

    Raises:
        TableAlreadyExistsError: The caller may not describe the kept table.
    """
    if (authz := authorization(context)) is None:
        return
    table_uuid = await run_in_threadpool(table_claims.uuid_at, database, location, segments)
    canonical = fga_ids.canonical_object_id(segments)
    try:
        await authz.require("can_get_metadata", fga_ids.table_object(table_uuid), label=fga_ids.addressed_object("table", canonical))
    except PermissionDeniedError:
        raise TableAlreadyExistsError(f"Table already exists: {'$'.join(segments)}") from None


async def require_relation(
    context: AuthzContext,
    *,
    relation: str,
    obj: str,
    label: str | None = None,
    **recorded: str,
) -> None:
    """Refuse unless the caller holds `relation` on the OpenFGA object `obj`, the decision audited.

    `label` names the object in a refusal: a table's or namespace's name, never its uuid. `recorded` are more fields of the
    audit record.

    Raises:
        PermissionDeniedError: The caller does not hold the relation.
    """
    if (authz := authorization(context)) is None:
        return
    await authz.require(relation, obj, label=label, **recorded)


async def require_any_relation(context: AuthzContext, *, doors: Sequence[Right], about: str) -> None:
    """Refuse unless the caller holds one of `doors`.

    One audit record is left: the door that admitted the caller, or a denial naming them all on `about`, the object the
    request is about.

    Raises:
        PermissionDeniedError: The caller holds none of them.
    """
    if (authz := authorization(context)) is None:
        return
    if not await holds_any(authz.client, user=authz.subject, doors=doors):
        raise refusal_of_any(user=authz.subject, doors=doors, about=about)


async def require_relation_on_a_path(
    context: AuthzContext,
    *,
    relation: str,
    obj: str | None,
    path: str,
) -> None:
    """Refuse unless the caller holds `relation` on `obj`, the object at a `path` the caller's own data named.

    A shallow clone's source is such a path. The refusal names the path alone, and is the same when nothing is there
    (`obj` is `None`), so it does not tell whether a table lives there.

    Raises:
        PermissionDeniedError: The caller does not hold the relation, or nothing is at `path`. The latter is refused where
            authorization is off too.
    """
    authz = authorization(context)
    if obj is None:
        raise refusal_of_absent(user=caller_subject(context.token), relation=relation, label=path)
    if authz is None:
        return
    try:
        # Asked without a label, which the audit record would give as the table's name.
        await authz.require(relation, obj)
    except PermissionDeniedError:
        raise PermissionDeniedError(f"{relation} required on {path}") from None


async def label_copy_judge(context: AuthzContext, *, table: table_claims.DoorTable, expressions: Sequence[str]) -> Callable[[lance.LanceDataset], None] | None:
    """What refuses an `add_columns` or `update` that copies a classified column without `can_classify` on the table.

    Lance copies the values into a column without the label, which a writer could then read raw through a vended
    credential. A copy made outside the catalog is not stopped here.

    The write calls the judge from its worker thread with each version it plans on, before it reads that version. The
    judge asks OpenFGA on the event loop of this call, so call this from the request's loop and never call the judge
    there, which would deadlock. It raises `PermissionDeniedError` where an expression is not shown to read no classified
    column, or the labels cannot be read, and the caller does not hold `can_classify`.

    `None` where authorization is off.
    """
    if (authz := authorization(context)) is None:
        return None
    loop = asyncio.get_running_loop()
    obj = fga_ids.table_object(table.resolved.require_uuid())
    label = fga_ids.canonical_object_id(table.segments)
    may_classify = False

    def judge(dataset: lance.LanceDataset) -> None:
        nonlocal may_classify
        if may_classify:
            return
        try:
            suspects = commits.expressions_that_may_read_a_label(dataset, expressions)
        except OSError:
            log.warning("copy_labels_unreadable", exc_info=True)
            reason = "which of its columns are classified could not be read, so any expression may read one"
        else:
            if not suspects:
                return
            log.info("copy_of_a_label_asks_can_classify", extra={"expressions": suspects})
            reason = (
                f"the expression {_echoed(suspects[0])} reads a classified column, or Lance cannot plan it without the classified columns, "
                "so check its spelling"
            )
        try:
            asyncio.run_coroutine_threadsafe(authz.require("can_classify", obj, label=label), loop).result()
        except PermissionDeniedError:
            raise PermissionDeniedError(f"can_classify required on {label}: {reason}") from None
        may_classify = True

    return judge


def _echoed(value: str) -> str:
    """As much as a refusal repeats of a caller's text, which can be as long as the body."""
    return repr(value) if len(value) <= _ECHOED else f"{value[:_ECHOED]!r}… ({len(value)} characters)"


def refuse_unnameable_labels(values: Iterable[tuple[str, str]], *, door: str) -> None:
    """Refuse a label value OpenFGA cannot take as a `classification` id.

    A check on such a value fails in OpenFGA, which a gate would report as an outage for what is the caller's bad input.

    Raises:
        InvalidInputError: One of the `(key, value)` pairs holds such a value; the message begins with `door`.
    """
    for key, value in sorted(values):
        if not fga_ids.is_object_id(fga_ids.addressed_object("classification", value)):
            raise InvalidInputError(
                f"{door}: {key} value {_echoed(value)} cannot name a classification (OpenFGA takes 1 to {_MAX_LABEL_VALUE_LENGTH} characters, "
                "none of them a space, a control character, ':' or '#', and not the wildcard '*')"
            )


async def require_classifier_to_set_labels(
    context: AuthzContext,
    *,
    door: str,
    obj: str,
    label: str,
    labels: Mapping[str, Mapping[str, str]],
) -> None:
    """Refuse `rask.*` field metadata unless the caller holds `can_classify` on `obj` and `can_apply` on each value.

    A label decides how a table's bytes may leave the store, so a create asks what setting the label later would ask.
    `obj` is the table, or the namespace of a table not made yet.

    Raises:
        InvalidInputError: A value cannot be a classification's id. Refused first, and where authorization is off too.
        PermissionDeniedError: The caller may not classify here, or may not apply one of the values.
    """
    if not labels:
        return
    refuse_unnameable_labels({(key, value) for keys in labels.values() for key, value in keys.items()}, door=door)
    if (authz := authorization(context)) is None:
        return
    await authz.require("can_classify", obj, label=label)
    for value in sorted({value for keys in labels.values() for value in keys.values()}):
        await authz.require("can_apply", fga_ids.addressed_object("classification", value))


async def require_run_rule_authority(context: AuthzContext, *, project: str | None) -> None:
    """Refuse unless the caller may set or remove a namespace's `rask.requires_run`.

    An admin of the namespace's project may, and the estate admin where no project owns the namespace.

    Raises:
        PermissionDeniedError: The caller is neither.
    """
    if (authz := authorization(context)) is None:
        return
    if project is not None:
        await authz.require("can_administer", fga_ids.project_object(project))
    else:
        await authz.require("can_declare_unowned_run_rule", context.settings.fga_root_object)


async def require_can_create_warehouse(
    context: AuthzContext,
    *,
    project: str,
) -> None:
    """Refuse unless the caller holds `can_create_warehouse` on the project, which must exist.

    Raises:
        PermissionDeniedError: The caller does not hold it.
    """
    if (authz := authorization(context)) is None:
        return
    await authz.require("can_create_warehouse", fga_ids.project_object(project))


async def require_may_grant_somewhere(context: AuthzContext) -> None:
    """Refuse unless the caller may grant on some object, or is the estate admin.

    It guards the search for people to grant to, so that a reader of one table cannot list the estate's people. A caller
    who may only pass on a rung outside the ladder (`creator`, `registrar`, `maintainer`, `tagger`, `classifier`) is
    refused.

    Raises:
        PermissionDeniedError: The caller may grant nowhere.
    """
    if (authz := authorization(context)) is None:
        return
    root = context.settings.fga_root_object
    if await check_recording_outage(authz.client, user=authz.subject, relation="can_administer_authz", obj=root):
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_administer_authz", subject=authz.subject, resource=root)
        return
    cut: list[Right] = []
    for rung in GRANTING_RUNGS:
        try:
            listing = await fga_reads.list_objects(
                authz.client, user=authz.subject, relation=rung.relation, object_type=rung.obj, deadline_seconds=context.settings.fga_list_deadline_seconds
            )
        except ServiceUnavailableError:
            audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation=rung.relation, subject=authz.subject, resource=rung.obj, reason="authz_unavailable")
            raise
        if listing.objects:
            audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation=rung.relation, subject=authz.subject, resource=min(listing.objects))
            return
        if listing.timed_out:
            cut.append(rung)
    if cut:
        # A list OpenFGA stopped before it found anything does not show that the caller may grant nowhere.
        for rung in cut:
            audit(AuditAction.AUTHZ, AuditOutcome.FAILURE, relation=rung.relation, subject=authz.subject, resource=rung.obj, reason="authz_unavailable")
        raise ServiceUnavailableError("OpenFGA stopped at its deadline before it found an object the caller may grant on")
    audit_refusal_of_any(user=authz.subject, doors=[Right(relation="can_administer_authz", obj=root), *GRANTING_RUNGS], about=root)
    log.info("access_denied", extra={"relation": "may_grant", "object": "any"})
    raise PermissionDeniedError("a principal is searched for by a caller who may grant: can_administer_authz on the estate, or a grant rung on some object")
