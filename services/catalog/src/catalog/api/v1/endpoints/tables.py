"""The endpoints that list, declare, describe, move, drop, restore and protect tables."""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from typing import Final, NoReturn, cast
from uuid import uuid4

import anyio
import lance
from fastapi import APIRouter, Response
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    DeclareTableRequest,
    DeclareTableResponse,
    DeregisterTableRequest,
    DeregisterTableResponse,
    DescribeTableRequest,
    DescribeTableResponse,
    DropTableResponse,
    GetTableStatsRequest,
    GetTableStatsResponse,
    InternalError,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    ListTablesResponse,
    PermissionDeniedError,
    RegisterTableRequest,
    RegisterTableResponse,
    RenameTableRequest,
    RenameTableResponse,
    RestoreTableRequest,
    RestoreTableResponse,
    TableAlreadyExistsError,
    TableExistsRequest,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict

from catalog.api import idempotency as idem
from catalog.api import lineage_deps, table_pages
from catalog.api.announcing import Announcer, AnnouncerDep, Filing
from catalog.api.authz import decisions, door_gates, hierarchy, object_grants, write_doors
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.authz.rungs import SKIP_RECOVERY_WINDOW_RELATION
from catalog.api.dependencies import (
    ControlEmitterDep,
    DatabaseDep,
    DoorTableDep,
    LineageEmitterDep,
    NamespaceDep,
    NamespaceRootDep,
    ObjectUuids,
    ObjectUuidsDep,
    ResolvedTableDep,
    Resolver,
    ResolverDep,
    SettingsDep,
    StorageOptionsDep,
    TrashedUuidQuery,
    VendorDep,
    declared_base_judge,
    governed_storage,
)
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.api.rask_params import RaskFlag
from catalog.api.security import Caller, CurrentToken, actor_of, record_actor_of
from catalog.core import json_arrow, native, provenance_guard, table_objects
from catalog.core.base_judge import BaseJudge
from catalog.core.config import Settings
from catalog.core.formats import refuse_properties_kept_nowhere, reject_unsupported_properties
from catalog.core.identifiers import UUID_PROPERTY, parse_identifier, reconcile_body_id, rename_destination
from catalog.core.lineage_emit import (
    DECLARE_TABLE,
    DEREGISTER_TABLE,
    DROP_TABLE,
    REGISTER_TABLE,
    RENAME_TABLE,
    RESTORE_TABLE,
)
from catalog.core.namespace import open_resolved_dataset_unchecked, warn_if_mixed_file_versions
from catalog.core.vending import (
    CredentialVendor,
    ModeBVendor,
    Tier,
    VendableBases,
    dataset_facts,
    require_vendable_bases,
    role_session_name,
    unsanctioned_bases,
    vend_or_refuse,
)
from catalog.schemas import LastMaintenancePass, ProtectionResponse, SetProtectionRequest, TableTasks
from catalog.services import object_endings, object_uuids, protections, request_lease, table_bases, table_claims, trash_doors, trashing
from catalog.services.announcement_intents import (
    Announcement,
    ControlMessage,
    Evidence,
    NameResolves,
    TrashedUnder,
    Unregistered,
    unidentified_table_deregistered,
)
from catalog.services.registries import ProtectionChange
from catalog.services.table_claims import DoorTable, ResolvedTable
from catalog.services.table_search import SearchKey, TableSearch
from catalog.services.tables import creation, hidden_branches, reads, refs, registering, rename, retirement, schema, writes
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlAction
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit.features import CREATE_FORMAT, table_file_format
from lakehouse.naming import uuid_of
from lakehouse.problems.ns_errors import PartiallyAppliedError
from lakehouse.records import maintenance_outcomes, trash
from lakehouse.records import table_rows as lakehouse_table_rows
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashRecord
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

spec_router = APIRouter(prefix="/v1/table", tags=["table"])

#: The operations the Lance Namespace specification does not define.
management_router = APIRouter(prefix="/management/v1/table", tags=["table-management"])

#: What the page tokens of the listing of every table are sealed for.
_LISTING: Final = "tables"


@spec_router.get("", response_model_exclude_none=True)
async def list_all_tables(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    so: StorageOptionsDep,
    resolver: ResolverDep,
    tokens: ListingTokensDep,
    limit: ListLimit,
    page_token: str | None = None,
    include_declared: bool = True,
) -> ListTablesResponse:
    """List the tables of every warehouse.

    Only the tables the caller holds `can_get_metadata` on are answered, by full name and in name order.
    `include_declared=false` leaves out the tables that were declared and never written to; one whose bucket is gone or
    refuses the catalog stays in. A page may be short, or empty, while more tables follow: read on while the answer has a
    `page_token`. The tables of a deactivated warehouse are listed too, though every operation on them except revoking
    access is refused.

    Refused with 503 when a warehouse's storage has to be read and does not answer.
    """
    after = tokens.read(_LISTING, page_token, SearchKey)
    written_in = None if include_declared else so
    page, last = await table_pages.visible_tables(context, database, resolver, wanted=TableSearch(), after=after, limit=limit, written_in=written_in)
    return ListTablesResponse(tables=[table.name for table in page], page_token=tokens.seal(_LISTING, last))


def _vendable_bases(location: str, settings: Settings, so: StorageOptions, *, judge: BaseJudge) -> VendableBases | None:
    """The storage locations a credential for the table grants, or `None` where only the catalog may read it.

    That is so for a table with a classified column, which no storage grant can leave out since any file may hold it, and
    for one with an approved location that a storage policy cannot name.

    Raises:
        InvalidTableStateError: The table names a location the catalog did not approve.
    """
    facts = dataset_facts(location, so)
    bases = require_vendable_bases(location, facts, judge)
    if facts.classified or unsanctioned_bases(location, bases.bases, settings.multibase_data_base_list):
        return None
    return bases


def _mint(location: str, *, tier: Tier, bases: VendableBases, vendor: CredentialVendor, session_name: str) -> dict[str, str] | None:
    """The storage options of a new credential, with `expires_at_millis` among them, where Lance clients look for it."""
    vended = vend_or_refuse(vendor, table_location=location, tier=tier, session_name=session_name, bases=bases.bases, data_directories=bases.data_directories)
    if vended is None:
        return None
    # The secrets leave the catalog in this answer and nowhere else.
    return {**vended.as_storage_options().in_clear(), "expires_at_millis": str(vended.expires_at_millis)}


def _store_address(vendor: CredentialVendor) -> dict[str, str] | None:
    """The storage options of an answer that holds no key, or `None` where the catalog gives out no credentials.

    A Lance client that is not told the store asks AWS for the bucket.
    """
    options = vendor.store_options()
    return None if options is None else options.in_clear()


async def _vend_on_spec_door(
    ns: LanceNamespace,
    *,
    door: str,
    segments: list[str],
    table_uuid: str,
    location: str,
    context: AuthzContext,
    resolver: Resolver,
    so: StorageOptions,
    vendor: CredentialVendor,
    judge: BaseJudge,
    asked: bool,
) -> dict[str, str] | None:
    """Issue the strongest storage credential the caller's permissions on the table allow, and audit it.

    A Lance client given none signs with whatever its environment holds, so one is offered unasked. When it was not asked
    for (`asked` is false), a refusal or a failure is logged and `None` returned, so that a metadata read does not fail
    with the object store.

    Raises:
        PermissionDeniedError: The caller asked, and may not read the table's data.
        LanceNamespaceError: The caller asked, and the credential was refused or could not be issued.
    """
    try:
        bases = await run_in_threadpool(_vendable_bases, location, context.settings, so, judge=judge)
        if bases is None or isinstance(vendor, ModeBVendor):
            return None
        tier = await write_doors.spec_vend_tier(context, resolver=resolver, ns=ns, segments=segments, table_uuid=table_uuid, door=door)
        subject, resource = caller_subject(context.token), fga_ids.table_object(table_uuid)
        if tier is None:
            if asked:
                name = fga_ids.canonical_object_id(segments)
                audit(AuditAction.AUTHZ, AuditOutcome.DENY, relation="can_read_data", subject=subject, resource=resource, table=name)
                raise PermissionDeniedError(f"can_read_data required on table:{name} to vend credentials")
            return None
        options = await run_in_threadpool(partial(_mint, location, tier=tier, bases=bases, vendor=vendor, session_name=role_session_name(subject)))
    except LanceNamespaceError:
        if asked:
            raise
        log.warning("spec_vend_skipped", extra={"door": door, "table": "/".join(segments)}, exc_info=True)
        return None
    if options is not None:
        audit(AuditAction.VEND_CREDENTIALS, AuditOutcome.SUCCESS, subject=subject, resource=resource, tier=tier, door=door)
    return options


@spec_router.post("/{id}/declare", response_model_exclude_none=True)
async def declare_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    vendor: VendorDep,
    uuids: ObjectUuidsDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    body: DeclareTableRequest | None = None,
) -> DeclareTableResponse:
    """Reserve a name and a storage location for a table that has no data yet.

    Requires `can_create_table` on the namespace; the caller becomes the table's owner. The catalog chooses the location and
    answers it, with storage credentials to write the table there unless `vend_credentials` is false. Where the catalog
    gives out credentials, `storage_options` name the store in every answer and hold a key only when one is vended. The
    table exists once its first version is committed.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response, without its `storage_options`. The key is refused with 400 for any other request.

    Refused with 400 when the request names a `location` or asks for a format other than Lance, 404 when the namespace
    does not exist or the caller cannot see it (403 where the caller sees nothing above it), 406 when it sends other
    `properties`, which a declaration cannot keep, and 409 when the name is taken. When credentials were asked for and
    cannot be issued, the declaration is undone.
    """
    _refuse_an_unservable_declaration(body)
    segments = parse_identifier(id)
    converge = await keyed.begin(target=fga_ids.canonical_object_id(segments), takeover=announcer.landed)
    if converge.replay is not None:
        return DeclareTableResponse.model_validate(converge.replay.body)
    await hierarchy.require_parent_exists(resolver, segments, ns=ns)
    req = body or DeclareTableRequest()
    req.id = reconcile_body_id(segments, req.id)
    canonical = fga_ids.canonical_object_id(segments)
    claims = table_claims.claims_of(context.settings, database)
    # The database row comes first, then the grants, then the table itself, so no table stands without an owner. The row
    # owes the create until this request is done, and the catalog settles one that stopped.
    table_uuid = str(uuid4())
    named = NameResolves(segments=segments, uuid=table_uuid)
    await converge.intend([named], DeclareTableResponse(location=f"{root.rstrip('/')}/{table_uuid}", managed_versioning=True))
    grants = object_grants.GrantsBeforeWrite(context, resolver=resolver, segments=segments)
    declare = partial(
        creation.declare_table,
        ns,
        so,
        segments,
        root=root,
        claims=claims,
        holder=canonical,
        table_uuid=table_uuid,
        before_register=grants,
        after_register=partial(grants.parent_as_authorized, ns),
    )
    declaration = await _declare_or_take_back_the_grants(ns, declare=declare, grants=grants)

    async def _undo_declare() -> None:
        await run_in_threadpool(partial(creation.take_back_the_declaration, ns, so, segments, claims=claims, declared=declaration))

    async def _take_back_declare() -> None:
        await object_grants.undo_then_take_back(context, segments=segments, uuid=table_uuid, undo=_undo_declare, reason="not_announced")

    declared = _marker(
        announcer,
        context.token,
        named,
        segments=segments,
        operation=DECLARE_TABLE,
        uuids=await uuids.table(segments, location=declaration.location, uuid=table_uuid),
        source_uri=declaration.location,
    )
    declared_event = _table_event(
        context.token, named, action="table_declared", table_uuid=table_uuid, name=canonical, extra={"location": declaration.location}
    )
    async with _filed_or_undone(
        announcer, door="declare_table", target=fga_ids.table_object(table_uuid), announcements=[declared, declared_event], undo=_take_back_declare
    ) as filing:
        response = await _vended_declaration(
            ns,
            so,
            segments,
            context=context,
            resolver=resolver,
            req=req,
            location=declaration.location,
            table_uuid=table_uuid,
            undo=_undo_declare,
            vendor=vendor,
            judge=declared_base_judge(context.settings, database),
        )
        await filing.send(declared)
        await filing.send(declared_event)
    # The answer kept for a retry holds no credential, since that would store a secret.
    await run_in_threadpool(table_claims.settle_the_create, database, declaration.owed)
    await converge.remember(200, response.model_copy(update={"storage_options": None}))
    return response


def _refuse_an_unservable_declaration(body: DeclareTableRequest | None) -> None:
    """Refuse a declaration that names a location or any property, from the request alone."""
    reject_unsupported_properties(body.properties if body else None)
    provenance_guard.refuse_reserved_keys((body.properties if body else None) or {}, door="declare properties")
    refuse_properties_kept_nowhere(body.properties if body else None, door="declare")
    if body is not None and body.location:
        raise InvalidInputError(
            f"a declaration names no location: the catalog places a table it declares under the uuid it mints for it, got {body.location!r}"
        )


async def _declare_or_take_back_the_grants(
    ns: LanceNamespace, *, declare: Callable[[], creation.Declared], grants: object_grants.GrantsBeforeWrite
) -> creation.Declared:
    """Declare the table, taking its grants back when that fails."""
    try:
        return await run_in_threadpool(declare)
    except Exception:
        await grants.take_back_unless_standing(ns)
        raise


async def _vended_declaration(
    ns: LanceNamespace,
    so: StorageOptions,
    segments: list[str],
    *,
    req: DeclareTableRequest,
    location: str,
    table_uuid: str,
    undo: Callable[[], Awaitable[None]],
    context: AuthzContext,
    resolver: Resolver,
    vendor: CredentialVendor,
    judge: BaseJudge,
) -> DeclareTableResponse:
    """The answer to a declaration, with the store's address and a credential to write the table.

    When the credential cannot be issued the declaration is undone, since a retry would otherwise find the name taken.
    """
    response = DeclareTableResponse(location=location, storage_options=_store_address(vendor))
    if req.vend_credentials is not False and response.location:
        try:
            vended = await _vend_on_spec_door(
                ns,
                context=context,
                resolver=resolver,
                door="declare",
                segments=segments,
                table_uuid=table_uuid,
                location=response.location,
                so=so,
                vendor=vendor,
                judge=judge,
                asked=req.vend_credentials is True,
            )
        except Exception:
            await object_grants.undo_then_take_back(context, segments=segments, uuid=table_uuid, undo=undo, reason="vend_failed")
            raise
        response.storage_options = vended or response.storage_options
    response.managed_versioning = True
    return response


def _marker(
    announcer: Announcer,
    token: Caller | None,
    evidence: Evidence,
    *,
    segments: list[str],
    operation: str,
    uuids: DatasetUuids,
    source_uri: str | None = None,
    renamed_from: list[str] | None = None,
) -> Announcement:
    """The lineage event of a table's create, move or end, sent once `evidence` shows that it happened."""
    author = token.subject if token is not None else None
    marker = announcer.marker(segments, author=author, operation=operation, uuids=uuids, source_uri=source_uri, renamed_from=renamed_from)
    return Announcement(evidence=evidence, message=marker)


def _table_event(
    token: Caller | None,
    evidence: Evidence,
    *,
    action: ControlAction,
    table_uuid: str,
    name: str,
    extra: dict[str, object],
    named_by: DatasetUuids | None = None,
) -> Announcement:
    """A table's control event, sent once `evidence` shows that the change happened.

    `named_by` holds the uuids read before the change, when it ends or moves the table.
    """
    event = CatalogControlEvent(
        action=action,
        object_type="table",
        object_id=fga_ids.table_object(table_uuid),
        object_name=name,
        object_uuid=named_by.table_uuid if named_by is not None else None,
        namespace_uuid=named_by.namespace_uuid if named_by is not None else None,
        actor=actor_of(token),
        extra=extra,
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))


@asynccontextmanager
async def _filed_or_undone(
    announcer: Announcer, *, door: str, target: str, announcements: list[Announcement], undo: Callable[[], Awaitable[None]]
) -> AsyncGenerator[Filing]:
    """File the events of a change that already landed, undoing the change when they cannot be filed.

    An undo that fails is logged, and the caller gets the first failure.
    """
    async with AsyncExitStack() as stack:
        try:
            filing = await stack.enter_async_context(announcer.announcing(door=door, target=target, announcements=announcements))
        except Exception:
            try:
                await undo()
            except Exception as undo_exc:  # noqa: BLE001 — the refusal is the answer; what the undo left is logged for the operator
                log.error("unfiled_change_not_undone", extra={"door": door, "target": target, "error": f"{type(undo_exc).__name__}: {undo_exc}"[:300]})
            raise
        yield filing


def _refuse_a_branch_describe_cannot_honour(branch: str | None, *, named_by: str | None = None) -> None:
    """Refuse a branch other than main, named by itself or by a tag on it (`named_by`).

    Lance describes main only, and the answer has no field to say so, so the caller would take main's version for theirs.

    Raises:
        UnsupportedOperationError: The branch is not main.
    """
    remedy = f"Use the branch operations under /v1/table/{{id}}/branches, or read the branch through `count_rows`. (got {branch!r})"
    reads.refuse_a_branch_this_door_cannot_honour(branch, door="describe", remedy=f"{named_by}. {remedy}" if named_by else remedy)


@spec_router.post("/{id}/describe", response_model_exclude_none=True)
async def describe_table(
    *,
    id: str,
    table: DoorTableDep,
    context: AuthzContextDep,
    resolver: ResolverDep,
    so: StorageOptionsDep,
    vendor: VendorDep,
    body: DescribeTableRequest | None = None,
    with_table_uri: bool | None = None,
    load_detailed_metadata: bool | None = None,
    check_declared: bool | None = None,
) -> DescribeTableResponse:
    """Describe a table: its location, its properties and, when asked for, its schema and statistics.

    Requires `can_get_metadata` on the table. `version` or `tag` describes an earlier version. `load_detailed_metadata`
    adds the version, schema, statistics and metadata, and `check_declared` says whether the table was only declared
    and never written to. `version` and `tag` are sent in the body. The other two may be sent in the body or the query,
    and the body wins.

    Temporary storage credentials are answered too, unless `vend_credentials` is false: the strongest the caller's
    permissions allow. When `vend_credentials` is true a caller who may not read the data is refused with 403, and
    credentials that cannot be issued fail the request; when it is not set the answer then has none. A table with a
    classified column is always answered without credentials. Where the catalog gives out credentials, `storage_options`
    name the store in every answer and hold a key only when one is vended.

    Refused with 400 when both `version` and `tag` are sent, 404 when the table, version or tag does not exist, and 406 for
    a branch other than main, or a tag on one.
    """
    segments = parse_identifier(id)
    version = tag = vend_credentials = None
    if body is not None:
        # A field the body leaves out has the default False, which must not override the query.
        sent = body.model_fields_set
        segments = reconcile_body_id(segments, body.id)
        _refuse_a_branch_describe_cannot_honour(body.branch)
        # The body's `identity` is ignored: honouring it would let a caller act as somebody else.
        if "with_table_uri" in sent:
            with_table_uri = body.with_table_uri
        if "load_detailed_metadata" in sent:
            load_detailed_metadata = body.load_detailed_metadata
        if "check_declared" in sent:
            check_declared = body.check_declared
        version, tag, vend_credentials = body.version, body.tag, body.vend_credentials
    if tag is not None and version is not None:
        raise InvalidInputError("`tag` cannot be used together with `version` (spec 0.9)")
    response = await run_in_threadpool(
        _describe,
        table,
        so,
        with_table_uri=with_table_uri,
        load_detailed_metadata=load_detailed_metadata,
        check_declared=check_declared,
        version=version,
        tag=tag,
    )
    # Makes a Lance client commit through the catalog, which judges every commit (ADR 0157).
    response.managed_versioning = True
    response.storage_options = _store_address(vendor)
    if vend_credentials is not False and response.location:
        table_uuid = uuid_of(response.properties)
        if table_uuid is None:
            raise InternalError(f"table {segments} answers no uuid, so no credential can be vended for it")
        vended = await _vend_on_spec_door(
            table.namespace,
            context=context,
            resolver=resolver,
            door="describe",
            segments=segments,
            table_uuid=table_uuid,
            location=response.location,
            so=so,
            vendor=vendor,
            judge=table.judge,
            asked=vend_credentials is True,
        )
        response.storage_options = vended or response.storage_options
    return response


def _describe(
    table: DoorTable,
    so: StorageOptions,
    *,
    with_table_uri: bool | None,
    load_detailed_metadata: bool | None,
    check_declared: bool | None,
    version: int | None,
    tag: str | None,
) -> DescribeTableResponse:
    """Describe the table the request was authorized on, refusing if its name now leads to another. Blocks.

    Lance is asked only for the plain description. It misjudges whether a table registered at a nested location was ever
    written to, and then leaves out its version and schema, so the catalog reads those itself.
    """
    segments = table.segments
    try:
        if tag is not None:
            ref = refs.tag_reference(table.open_unchecked(so), tag)
            _refuse_a_branch_describe_cannot_honour(ref.branch, named_by=str(ref))
            version = ref.version
        # Lance describes the table whatever version is named, so opening the version is what refuses a missing one.
        pinned = open_resolved_dataset_unchecked(table.location, so, segments, version=version) if version is not None else None
        # Resolving the name already described the table, without asking for its uri.
        described = table.resolved.described if version is None and not with_table_uri else None
        if described is not None:
            response = described.model_copy(deep=True)
        else:
            request = DescribeTableRequest(id=segments, with_table_uri=with_table_uri, version=version)
            response = cast("DescribeTableResponse", native.call(table.namespace, "describe_table", request))  # typed by the method's name
        if response.location and load_detailed_metadata:
            _load_or_judge_declared(response, table, so, pinned=pinned)
        elif response.location and check_declared:
            response.is_only_declared = not table_objects.holds_a_version(response.location, so)
    except Exception:
        table.require_named()
        raise
    if described is not None:
        table.require_held()
    else:
        table.require_described_at(response.location)
    if (uuid := table.resolved.uuid) is not None:
        response.properties = {**(response.properties or {}), UUID_PROPERTY: uuid}
    return response


def _load_or_judge_declared(response: DescribeTableResponse, table: DoorTable, so: StorageOptions, *, pinned: lance.LanceDataset | None) -> None:
    """Add the detailed metadata to the answer, and whether the table was only declared.

    Raises:
        TableNotFoundError: The table holds a committed version that does not open.
    """
    if pinned is not None:
        dataset = pinned
    else:
        try:
            dataset = open_resolved_dataset_unchecked(table.location, so, table.segments)
        except TableNotFoundError:
            if table_objects.holds_a_version(str(response.location), so):
                raise
            response.is_only_declared = True
            # The file format the table's first version must be written in.
            response.metadata = CREATE_FORMAT.as_metadata()
            return
    response.is_only_declared = False
    _load_detailed_metadata(response, dataset)


def _load_detailed_metadata(response: DescribeTableResponse, dataset: lance.LanceDataset) -> None:
    """Add the dataset's version, schema, statistics, user metadata and file format to the answer."""
    stats = dataset.stats.dataset_stats()
    loaded = DescribeTableResponse.model_validate(
        {
            "version": dataset.version,
            "schema": json_arrow.table_schema_json(dataset.lance_schema),
            "stats": {"num_deleted_rows": int(stats["num_deleted_rows"]), "num_fragments": int(stats["num_fragments"])},
        }
    )
    response.version = loaded.version
    response.var_schema = loaded.var_schema
    response.stats = loaded.stats
    # A client that commits its own files must write them in this format.
    response.metadata = {**schema.user_schema_metadata(dataset.schema), **table_file_format(dataset).as_metadata()}


# The specification promises an empty body, and without `response_class` FastAPI sends `null`.
@spec_router.post("/{id}/exists", status_code=200, response_class=Response)
def table_exists(*, id: str, table: DoorTableDep, so: StorageOptionsDep, body: TableExistsRequest | None = None) -> Response:
    """Check that a table, or one version of it, exists.

    Requires `can_get_metadata` on the table. Answered with 200 and an empty body when it exists, and with 404 when the
    table or the `version` asked for does not.
    """
    reconcile_body_id(parse_identifier(id), body.id if body else None)
    if body is not None and body.version is not None:
        table.open_unchecked(so, version=body.version)
    else:
        table.require_held()
    return Response(status_code=200)


@spec_router.post("/{id}/drop", response_model_exclude_none=True)
async def drop_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    table: ResolvedTableDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    uuids: ObjectUuidsDep,
    resolver: ResolverDep,
    announcer: AnnouncerDep,
    so: StorageOptionsDep,
    force: RaskFlag = False,
    purge: RaskFlag = False,
) -> DropTableResponse:
    """Drop a table.

    Requires `can_drop` on the table. Where its warehouse keeps a recovery window, the table goes to the trash with its data
    and its grants, and can be restored until the window ends. Otherwise the drop is final, and its data is deleted.
    `purge=true` skips the window, and asks `can_skip_recovery_window` on the table too. The name is free at once. When data
    is left to be deleted later, `transaction_id` in the answer names a transaction to follow.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 404 when the table does not exist or the caller cannot see it (403 where the caller sees nothing above
    it), and 409 while it is protected, unless `force=true`, or when another request changed it meanwhile. A drop that
    keeps a recovery window is also refused with 409 while another request drops a namespace above the table. After a 5xx
    error the drop may still complete by itself.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    converge = await keyed.begin(target=canonical, captured=idem.capture(canonical, _resolved_object(table)), takeover=announcer.landed)
    if converge.replay is not None:
        return DropTableResponse.model_validate(converge.replay.body)

    table_uuid = table.require_uuid()
    window = await trash_doors.drop_grace_days(database, context.settings, segments)
    if purge and window > 0:
        await door_gates.require_relation(context, relation=SKIP_RECOVERY_WINDOW_RELATION, obj=fga_ids.table_object(table_uuid), label=canonical)
    await hierarchy.require_table_unprotected(database, table, force=force)
    known = await uuids.table(segments, uuid=table.uuid)
    grace = 0.0 if purge else window
    trashed = grace > 0
    above = await object_grants.namespaces_above(resolver, segments) if trashed else []
    # A recoverable drop is known to have landed by its own id on the table's row. A final one leaves no trace of who made
    # it, so when this request stops and another ends the table, both are announced, and a retry under the key runs again.
    drop = uuid4().hex
    landed: Evidence = (
        TrashedUnder(uuid=table_uuid, attempt=drop) if trashed else Unregistered(segments=segments, uuid=table_uuid, location=table.location or "")
    )
    dropped = _marker(announcer, context.token, landed, segments=segments, operation=DROP_TABLE, uuids=known)
    dropped_event = _table_event(
        context.token, landed, action="table_dropped", table_uuid=table_uuid, name=canonical, extra={"recoverable": trashed}, named_by=known
    )
    if trashed:
        await converge.intend([landed], DropTableResponse(transaction_id=fga_ids.canonical_object_id([*segments, table_uuid])))
    async with announcer.announcing(door="drop_table", target=fga_ids.table_object(table_uuid), announcements=[dropped, dropped_event]) as filing:
        response, owed = await retirement.drop_resolved(
            ns,
            context.settings,
            table,
            dropping=retirement.Dropping(
                segments=segments,
                table_uuid=table_uuid,
                known=known,
                dropped_by=record_actor_of(context.token),
                drop=drop,
                grace=grace,
                above=above,
                force=force,
            ),
            owe=partial(filing.owe, announcement=dropped_event),
            so=so,
            database=database,
        )
        # Sent before the revoke, so that a revoke that fails leaves the drop announced.
        await filing.send(dropped)
        # A table in the trash keeps its grants, or its owner could not restore it. One whose data is still to be deleted
        # keeps them so that its caller can follow the transaction.
        if not trashed and response.transaction_id is None:
            await object_grants.revoke_ownership(context, obj=fga_ids.table_object(table_uuid), origin="lifecycle_delete")
        await filing.sent(owed)
    await converge.remember(200, response)
    return response


def _resolved_object(table: ResolvedTable) -> str | None:
    """The authorization object of the table, `table:<uuid>`, or `None` when its name leads to no table with a uuid."""
    return fga_ids.table_object(table.uuid) if table.location is not None and table.uuid is not None else None


@spec_router.post("/{id}/deregister", response_model_exclude_none=True)
async def deregister_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    table: ResolvedTableDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    uuids: ObjectUuidsDep,
    control: ControlEmitterDep,
    announcer: AnnouncerDep,
    body: DeregisterTableRequest | None = None,
    force: RaskFlag = False,
) -> DeregisterTableResponse:
    """Take a table out of the catalog and leave its data where it is.

    Requires `can_deregister` on the table; only the estate administrator may deregister a table the catalog holds no
    identity for. The table's grants, labels, contract and other records end with it, and registering its location again
    makes a new table. Deleted branches that could still be restored are removed for good first, even when the request then
    fails. The answer names the location.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 404 when the table does not exist or the caller cannot see it (403 where the caller sees nothing above
    it), and 409 while it is protected, unless `force=true`, or while maintenance or a branch operation holds its history.
    """
    named = fga_ids.canonical_object_id(parse_identifier(id))
    unidentified = table.location is not None and table.uuid is None
    captured = fga_ids.addressed_object("table", named) if unidentified else _resolved_object(table)
    converge = await keyed.begin(target=named, captured=idem.capture(named, captured), takeover=announcer.landed)
    if converge.replay is not None:
        return DeregisterTableResponse.model_validate(converge.replay.body)

    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    canonical = fga_ids.canonical_object_id(segments)
    if unidentified:
        response = await _deregister_unidentified(ns, database, table=table, announcer=announcer, converge=converge, token=context.token, segments=segments)
        await converge.remember(200, response)
        return response
    await hierarchy.require_table_unprotected(database, table, force=force)
    table_uuid = table.require_uuid()
    table = await retirement.settle_a_restored_table(ns, database, table=table, canonical=canonical)
    known = await uuids.table(segments, uuid=table.uuid)
    # Nothing tells who ended a table, so when this request stops and another drops the table, both are announced.
    gone = Unregistered(segments=segments, uuid=table_uuid, location=table.location or "")
    detached = _marker(announcer, context.token, gone, segments=segments, operation=DEREGISTER_TABLE, uuids=known)
    detached_event = _table_event(context.token, gone, action="table_deregistered", table_uuid=table_uuid, name=canonical, extra={}, named_by=known)
    await converge.intend([gone], DeregisterTableResponse(id=segments, location=table.location))
    # Deleted branches are purged while the table is still registered. After the detach nothing would be left to end one
    # whose purge failed.
    telling = await hidden_branches.telling(control, table_uuid=table_uuid, table_name=canonical, actor=actor_of(context.token))
    async with (
        hidden_branches.ending(context.settings.storage_options(plane="data"), database, table_uuid=table_uuid, telling=telling) as purged,
        announcer.announcing(door="deregister_table", target=fga_ids.table_object(table_uuid), announcements=[detached, detached_event]) as filing,
    ):
        for branch in purged:
            audit(
                AuditAction.DEREGISTER_HIDDEN_BRANCH_PURGED,
                AuditOutcome.SUCCESS,
                subject=caller_subject(context.token),
                resource=fga_ids.table_object(table_uuid),
                branch=branch,
            )
        response = await retirement.detach(ns, context.settings, database, table=table, segments=segments, force=force)
        await object_endings.end_what_it_keeps(database, "table", uuid=table_uuid)
        # Sent before the revoke, so that a revoke that fails leaves the detach announced.
        await filing.send(detached)
        await object_grants.revoke_ownership(context, obj=fga_ids.table_object(table_uuid), origin="lifecycle_delete")
        await filing.send(detached_event)
    await converge.remember(200, response)
    return response


async def _deregister_unidentified(
    ns: LanceNamespace,
    database: Database,
    *,
    table: ResolvedTable,
    announcer: Announcer,
    converge: idem.Converge,
    token: Caller | None,
    segments: list[str],
) -> DeregisterTableResponse:
    """Detach a table that has no uuid, and announce it by name.

    It sends no lineage event, which must name its table by uuid.
    """
    canonical = fga_ids.canonical_object_id(segments)
    location = table.location or ""
    detached = unidentified_table_deregistered(segments, location=location, actor=actor_of(token))
    await converge.intend([detached.evidence], DeregisterTableResponse(id=segments, location=table.location))
    async with announcer.announcing(door="deregister_table", target=fga_ids.addressed_object("table", canonical), announcements=[detached]) as filing:
        async with filing.changing():
            response = await retirement.detach_unidentified(ns, database, table=table, segments=segments)
        log.warning("unidentified_table_deregistered", extra={"table": canonical, "location": location})
        await filing.send(detached)
    return response


@spec_router.post("/{id}/register", response_model_exclude_none=True)
async def register_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    body: RegisterTableRequest,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    so: StorageOptionsDep,
    uuids: ObjectUuidsDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    vendor: VendorDep,
) -> RegisterTableResponse:
    """Register a table that already exists in storage under a name.

    Requires `can_register_table` on the namespace, which a `modifier` holds, and on its warehouse, which a `registrar` or
    a `modifier` of the warehouse holds, since the files may lie anywhere in its bucket. The caller becomes the table's
    owner. `location` is a path relative to the storage root of the namespace. The data stays where it is, and from then
    on belongs to this table alone. A shallow clone may be registered by a caller who may read and tag each table it was
    cloned from.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 400 when the location is outside the storage root, inside storage the catalog reserves or part of
    another table, one in the trash included; when it is too long for a write credential to name, in which case the error
    says how many characters fit; or when the table there mixes data file versions, was created without stable row ids, or
    reads files from a location the catalog has not approved. It is refused with 403 when the table is a clone of one the
    caller may not read or tag, 404 when the namespace does not exist or the caller cannot see it (403 where the caller
    sees nothing above it), 406 when the table uses a Lance feature the catalog does not support or the request sends
    `properties` or the mode `Overwrite`, and 409 when the name is taken, or (code 14) while another request is changing
    the table or the namespace; retry that one. A refused registration leaves nothing behind. When undoing it fails, the
    error says so and the catalog finishes later.
    """
    registering.refuse_an_unservable_registration(body)
    registration_context = table_bases.RegistrationContext(
        root=root,
        control=table_claims.control_root(context.settings),
        configured=context.settings.external_blob_bases_for(parse_identifier(id)[0]),
        data_allowlist=context.settings.multibase_data_base_list,
        governed=governed_storage(context.settings, database),
        holder=fga_ids.canonical_object_id(parse_identifier(id)),
        database=database,
        vendor=vendor,
    )
    body.location = table_bases.require_registrable_location(
        body.location,
        root=root,
        control_root=context.settings.registry_root,
        # Of every warehouse: a credential for a table registered inside an approved location would open the files other
        # tables keep there.
        configured=[*context.settings.external_blob_base_list, *registration_context.data_allowlist],
    )
    converge = await keyed.begin(target=fga_ids.canonical_object_id(parse_identifier(id)), takeover=announcer.landed)
    if converge.replay is not None:
        return RegisterTableResponse.model_validate(converge.replay.body)

    segments = parse_identifier(id)
    await hierarchy.require_parent_exists(resolver, segments, ns=ns)
    body.id = reconcile_body_id(segments, body.id)
    registration = registering.Registration(
        id=id,
        segments=segments,
        canonical=fga_ids.canonical_object_id(segments),
        table_uuid=str(uuid4()),
        relative=body.location,
        ns=ns,
        settings=context.settings,
        so=so,
        database=database,
        claims=table_claims.claims_of(context.settings, database),
        context=registration_context,
    )
    async with database.reading() as session:
        held = await lakehouse_table_rows.at_path(session, location=registration.location)
    if held is not None:
        await _refuse_a_held_location(registration, held)
    asked = await _require_clone_sources(context, location=registration.location, so=so, registration_context=registration_context)
    await converge.intend([NameResolves(segments=segments, uuid=registration.table_uuid)], RegisterTableResponse(location=body.location))
    owed = await registering.claim_the_location(registration)
    response = await _register_or_take_back(registration, body, owed, context=context, resolver=resolver)
    location = await _registered_or_detached(registration, owed, context=context)
    await _require_parent_or_deregister(registration, owed, context, resolver=resolver)
    admission = await _admit_or_detach(registration, owed, asked, context=context)
    announcements = await _registration_announcements(registration, location, announcer=announcer, token=context.token, uuids=uuids)
    async with _filed_or_undone(
        announcer,
        door="register_table",
        target=fga_ids.table_object(registration.table_uuid),
        announcements=announcements,
        undo=partial(_take_back_the_registration, registration, admission, context=context, reason="not_announced"),
    ) as filing:
        await _record_or_take_back(registration, admission, context=context)
        await run_in_threadpool(partial(table_bases.settle_admitted, admission.admitted, context=registration.context))
        for announcement in announcements:
            await filing.send(announcement)
    await registering.settle_the_registration(registration, admission)
    await converge.remember(200, response)
    return response


async def _refuse_a_held_location(registration: registering.Registration, held: TableRow) -> NoReturn:
    """Refuse a registration at a location that the row `held` has, before the dataset there is read.

    Where the name already leads to that table, its record of approved locations is brought up to date first. Nothing is
    registered with Lance: a name that is free for the moment may be the one an undrop or a rename is about to put back.
    No grant is written either. A rename may have moved the table, and a link to this namespace would give its readers
    back the access the move took.

    Raises:
        InvalidInputError: Another table, or a dropped one, holds the location.
        TableAlreadyExistsError: The name holds the table.
        ConcurrentModificationError: Another request is changing the table's name.
    """
    if held.dropped or held.name != registration.canonical:
        log.warning("register_refused_held_location", extra={"table": registration.id, "location": held.path, "holder": held.name})
        raise table_bases.occupied_location_refusal(registration.relative)
    resolved = await run_in_threadpool(table_claims.resolve, registration.ns, registration.database, registration.segments)
    if held.owed_step is not None or resolved.location is None or resolved.claim != held:
        raise ConcurrentModificationError(f"cannot register {registration.canonical}: another request is changing the table; describe it and retry")
    await registering.converge_a_registration_made_again(registration, resolved.location, table_uuid=held.uuid)
    raise TableAlreadyExistsError(f"table already exists: {registration.canonical}")


async def _register_or_take_back(
    registration: registering.Registration, body: RegisterTableRequest, owed: table_claims.Marked, *, context: AuthzContext, resolver: Resolver
) -> RegisterTableResponse:
    """Write the table's grants and register it with Lance, taking both back when nothing was registered.

    When a failure leaves that unknown, both stay and the catalog settles them later.
    """
    take_back = partial(
        object_grants.undo_then_take_back,
        context,
        segments=registration.segments,
        uuid=registration.table_uuid,
        undo=partial(registering.release_the_location, registration, owed),
        reason="not_registered",
    )
    try:
        await object_grants.seed_before_write(context, resolver=resolver, segments=registration.segments, uuid=registration.table_uuid)
    except Exception:
        await take_back()
        raise
    try:
        response = await run_in_threadpool(native.call, registration.ns, "register_table", body)
    except Exception:
        if await run_in_threadpool(table_claims.resolves_at, registration.ns, registration.segments, owed.path) is False:
            await take_back()
        else:
            await run_in_threadpool(table_claims.leave_to_the_catalog, registration.database, owed)
        raise
    return cast("RegisterTableResponse", response)  # typed by the method's name


async def _registered_or_detached(registration: registering.Registration, owed: table_claims.Marked, *, context: AuthzContext) -> str:
    """The location Lance describes the table at, undoing the registration when it is not the one claimed."""
    try:
        return await registering.require_registered_where_claimed(registration, owed)
    except Exception:
        await _detach_and_take_back(registration, owed, context=context, reason="refused")
        raise


async def _detach_and_take_back(registration: registering.Registration, owed: table_claims.Marked, *, context: AuthzContext, reason: str) -> None:
    """Undo the registration, then take its grants back once it is gone."""
    await object_grants.undo_then_take_back(
        context,
        segments=registration.segments,
        uuid=registration.table_uuid,
        undo=partial(registering.detach_the_registration, registration, owed),
        reason=reason,
    )


async def _require_parent_or_deregister(
    registration: registering.Registration, owed: table_claims.Marked, context: AuthzContext, *, resolver: Resolver
) -> None:
    """Undo and refuse a registration whose namespace was replaced since it was authorized, or is being dropped.

    Asked once the table is registered, because a registration names its namespace and does not hold it.
    """
    try:
        await object_grants.require_parent_as_authorized(registration.ns, resolver=resolver, resource="table", segments=registration.segments)
    except Exception:
        await object_grants.undo_a_create_whose_parent_is_unread(
            context,
            resource="table",
            segments=registration.segments,
            uuid=registration.table_uuid,
            undo=partial(registering.detach_the_registration, registration, owed),
            remedy="the catalog detaches it once the registration's lease has passed",
        )
        raise


async def _admit_or_detach(
    registration: registering.Registration, owed: table_claims.Marked, asked: set[str], *, context: AuthzContext
) -> registering.Admission:
    """Judge the dataset the table was registered at, undoing the registration when it is refused.

    Raises:
        PartiallyAppliedError: It was refused and could not be undone.
    """
    table_id = registration.id
    try:
        return await registering.admit_the_registration(registration, owed, asked)
    except Exception as refusal:
        try:
            await registering.detach_the_registration(registration, owed)
        except Exception as undo_exc:
            log.error("register_refusal_compensation_failed", extra={"table": table_id, "error": str(undo_exc)})
            raise PartiallyAppliedError(
                f"the dataset at {table_id} was refused ({refusal}) but its registration could not be detached",
                extensions={
                    "table": table_id,
                    "attached": True,
                    "refused": "refused" if isinstance(refusal, InvalidInputError) else "unjudged",
                    "remedy": "the catalog detaches it once the registration's lease has passed",
                },
            ) from undo_exc
        await object_grants.take_back_seed(
            context,
            segments=registration.segments,
            uuid=registration.table_uuid,
            reason="refused",
        )
        raise


async def _record_or_take_back(registration: registering.Registration, admission: registering.Admission, *, context: AuthzContext) -> None:
    """Record what the registration was admitted with, undoing the registration when that fails."""
    try:
        await registering.record_the_admission(registration, admission)
    except registering.AdmissionKeptError as kept:
        # A tag it put on a table it was cloned from still stands. Only the name is detached here, and the catalog releases
        # the tag, the grants and the row later.
        try:
            await registering.deregister(registration)
        except Exception as undo_exc:  # noqa: BLE001 — the catalog's undo detaches a name that still resolves
            log.error("register_refusal_compensation_failed", extra={"table": registration.id, "error": str(undo_exc)})
        raise kept.failure from kept
    except Exception:
        await _detach_and_take_back(registration, admission.owed, context=context, reason="refused")
        raise


async def _take_back_the_registration(registration: registering.Registration, admission: registering.Admission, *, context: AuthzContext, reason: str) -> None:
    """Undo the admitted registration, then take its grants back once it is gone."""
    await object_grants.undo_then_take_back(
        context,
        segments=registration.segments,
        uuid=registration.table_uuid,
        undo=partial(registering.undo_the_admitted_registration, registration, admission),
        reason=reason,
    )


async def _registration_announcements(
    registration: registering.Registration, location: str, *, announcer: Announcer, token: Caller | None, uuids: ObjectUuids
) -> list[Announcement]:
    """The events of a registration. `location` is the full address, since a reader cannot open the relative one."""
    named = NameResolves(segments=registration.segments, uuid=registration.table_uuid)
    registered = _marker(
        announcer,
        token,
        named,
        segments=registration.segments,
        operation=REGISTER_TABLE,
        uuids=await uuids.table(registration.segments, location=location, uuid=registration.table_uuid),
        source_uri=location,
    )
    registered_event = _table_event(
        token, named, action="table_registered", table_uuid=registration.table_uuid, name=registration.canonical, extra={"location": location}
    )
    return [registered, registered_event]


async def _require_clone_sources(
    context: AuthzContext, *, location: str, so: StorageOptions, registration_context: table_bases.RegistrationContext
) -> set[str]:
    """Refuse a shallow clone unless the caller may read and tag every table it reads files of, and answer their uuids.

    The refusal is the same whether or not the catalog knows a table there, and names only the path the clone itself holds,
    so that nobody learns of a table this way. Which table it was is logged.

    Raises:
        InvalidInputError: The location is too long for a write credential.
        PermissionDeniedError: The caller may not read or tag a source, or the catalog governs no table there.
        ServiceUnavailableError: The store or the database did not answer.
        UnsupportedOperationError: The dataset uses a Lance feature that is not supported.
        InternalError: The dataset is there and cannot be read.
    """
    clone = await run_in_threadpool(table_bases.judge_before_registering, location, so, registration_context)
    if clone is None:
        return set()
    for source in clone.sources:
        try:
            for relation in table_bases.CLONE_RELATIONS:
                await door_gates.require_relation_on_a_path(context, relation=relation, obj=fga_ids.table_object(source.table_uuid), path=source.location)
        except PermissionDeniedError:
            log.warning("register_refused_clone_source", extra={"location": location, "source": source.table})
            raise
    if clone.ungoverned is not None:
        log.warning("register_refused_ungoverned_clone_source", extra={"location": location, "source": clone.ungoverned})
        await door_gates.require_relation_on_a_path(context, relation=table_bases.CLONE_RELATIONS[0], obj=None, path=clone.ungoverned)
    return {source.table_uuid for source in clone.sources}


@management_router.get("/{id}/protection", response_model_exclude_none=True)
async def get_table_protection(
    id: str,  # noqa: ARG001
    table: ResolvedTableDep,
    database: DatabaseDep,
) -> ProtectionResponse:
    """Read whether a table is protected from being dropped.

    Requires `can_get_metadata` on the table. `set_by` names who protected it.
    """
    canonical = fga_ids.canonical_object_id(table.segments)
    table_uuid = table.require_uuid()
    armer = await protections.armer(database, table_uuid)
    return ProtectionResponse(id=canonical, protected=armer is not None, set_by=armer)


@management_router.get("/{id}/tasks", response_model_exclude_none=True)
async def get_table_tasks(
    *,
    id: str,
    resolver: ResolverDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    uuid: TrashedUuidQuery = None,
) -> TableTasks:
    """Read what is pending for a table and how its last maintenance went.

    Requires `can_get_metadata` on the table. `trash` holds one entry for each dropped table of this name that the caller
    may see, with the `uuid` an undrop takes. After its `expires_at` it cannot be restored, its grants are revoked and its
    data is deleted. `maintenance` is the last maintenance pass of the table that holds the name now, and is left out when
    there was none, or when `uuid` names a dropped table.
    """
    segments = parse_identifier(id)
    trashed = [trash_doors.entry(record) for record in await resolver.admitted_trash("table", segments)]
    last = None if uuid is not None else await _last_maintenance_pass(context, resolver, database, segments=segments)
    return TableTasks(trash=trashed, maintenance=last)


async def _last_maintenance_pass(context: AuthzContext, resolver: Resolver, database: Database, *, segments: list[str]) -> LastMaintenancePass | None:
    """The last maintenance pass of the table that holds the name now, or `None` for a caller who may not describe it.

    When the name also has dropped tables, the request was authorized on those, so the live one is checked here.
    """
    try:
        live = await resolver.object("table", segments)
    except object_uuids.UnidentifiedObjectError:
        return None
    if live is None:
        return None
    if await resolver.trashed("table", segments) and (authz := decisions.authorization(context)) is not None:
        allowed = await decisions.check_recording_outage(authz.client, user=authz.subject, relation="can_get_metadata", obj=live)
        if not allowed:
            # The request is answered without the pass and not refused, so no denial is audited.
            return None
        audit(AuditAction.AUTHZ, AuditOutcome.ALLOW, relation="can_get_metadata", subject=authz.subject, resource=live)
    async with database.reading() as session:
        record = await maintenance_outcomes.read_outcome(session, live.partition(":")[2])
    return None if record is None else LastMaintenancePass.of(record)


@management_router.post("/{id}/undrop", response_model_exclude_none=True)
async def undrop_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    settings: SettingsDep,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    uuids: ObjectUuidsDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    uuid: TrashedUuidQuery = None,  # noqa: ARG001
) -> RegisterTableResponse:
    """Restore a dropped table under the name it had.

    Requires `can_drop` on the dropped table. Its data, versions, grants and records come back as they were; the caller is
    granted nothing. When several tables were dropped under the name, `uuid` says which one.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 404 when no dropped table has the name or the caller can see none that had it (403 where the caller sees
    nothing above it). It is refused with 409 after the recovery window ended, when several
    tables were dropped under the name and `uuid` is not sent (the error lists them), when another table holds the
    name, and when the namespace was replaced or is being dropped. A refused restore leaves the table in the trash.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    converge = await keyed.begin(target=canonical, takeover=announcer.landed)
    if converge.replay is not None:
        return RegisterTableResponse.model_validate(converge.replay.body)
    so = settings.storage_options()
    restoring = await _the_drop_to_restore(ns, resolver, segments=segments, canonical=canonical)
    # The record holds a percent-encoded URL, and Lance registers only a relative path, which it takes as it stands.
    location = restoring.record.location
    body = RegisterTableRequest(id=segments, location=table_objects.relative_location(location, root=root))
    named = NameResolves(segments=segments, uuid=restoring.uuid)
    restored = _marker(
        announcer,
        context.token,
        named,
        segments=segments,
        operation=REGISTER_TABLE,
        uuids=await uuids.table(segments, location=location, uuid=restoring.uuid),
        source_uri=location,
    )
    restored_event = _table_event(context.token, named, action="table_undropped", table_uuid=restoring.uuid, name=canonical, extra={})
    await converge.intend([named], RegisterTableResponse(location=body.location))
    undrop = uuid4().hex
    async with announcer.announcing(door="undrop_table", target=fga_ids.table_object(restoring.uuid), announcements=[restored, restored_event]) as filing:
        # One statement both judges and claims the row, so an undrop and the end of its window cannot both win.
        async with database.writing() as session:
            claimed = await trashing.claim_undrop(session, [restoring.uuid], by=undrop)
        if not claimed:
            return await _answer_an_unclaimed_undrop(ns, database, restoring, resolver=resolver)
        claim = _ClaimedUndrop(table=restoring.uuid, canonical=canonical, location=location, by=undrop)
        response = await _reattach_claimed(ns, database, claimed=claim, body=body)
        await _require_the_undrop_admitted(ns, database, restoring.record, resolver=resolver, claimed=claim)
        await run_in_threadpool(warn_if_mixed_file_versions, location, so, table=canonical)

        # The grants are the ones the drop kept. Granting the caller here would make an owner nobody chose.
        await filing.send(restored)
        async with database.writing() as session:
            if await trashing.finish_undrop(session, [restoring.uuid], by=undrop):
                raise InternalError(
                    f"the undrop of {canonical} registered it after its claim lapsed and its grants were released; deregister it and ask its owner"
                )
            owed = await filing.owe(session, restored_event)
        await filing.sent(owed)
    await converge.remember(200, response)
    return response


class _ClaimedUndrop(BaseModel):
    """An undrop's claim on a dropped table: its uuid, the name and location it returns to, and the undrop's own id."""

    model_config = ConfigDict(frozen=True)

    table: str
    canonical: str
    location: str
    by: str


async def _reattach_claimed(ns: LanceNamespace, database: Database, *, claimed: _ClaimedUndrop, body: RegisterTableRequest) -> RegisterTableResponse:
    """Register a claimed table again, giving up the claim when nothing was registered.

    A failure that leaves that unknown keeps the claim, which the catalog settles later.

    Raises:
        TableAlreadyExistsError: Another object took the name.
    """
    try:
        await registering.take_the_location_back(database, location=claimed.location, canonical=claimed.canonical, record_uuid=claimed.table)
    except Exception:
        async with database.writing() as session:
            await trashing.withdraw_step(session, [claimed.table], step="undrop", by=claimed.by)
        raise
    try:
        registered = await run_in_threadpool(native.call, ns, "register_table", body)
        return cast("RegisterTableResponse", registered)  # typed by the method's name
    except TableAlreadyExistsError as taken:
        if (await run_in_threadpool(table_claims.resolve, ns, database, parse_identifier(claimed.canonical))).uuid != claimed.table:
            async with database.writing() as session:
                await trashing.withdraw_step(session, [claimed.table], step="undrop", by=claimed.by)
            raise TableAlreadyExistsError(f"cannot undrop {claimed.canonical}: another object took the name; rename or drop it first") from taken
        log.info("undrop_table_already_registered", extra={"table": claimed.canonical})
        return RegisterTableResponse(location=claimed.location)


async def _require_the_undrop_admitted(ns: LanceNamespace, database: Database, record: TrashRecord, *, resolver: Resolver, claimed: _ClaimedUndrop) -> None:
    """Return a restored table to the trash when its namespace was replaced or is being dropped, or that is not known.

    Raises:
        ConcurrentModificationError: The namespace changed, and the table is back in the trash.
        LeftToTheCatalogError: The namespace changed, and the table stands until the catalog settles it.
        ServiceUnavailableError: The store or the database did not answer.
    """
    try:
        await object_grants.require_undrop_admitted(ns, resolver, record)
    except Exception as unadmitted:
        undone = await _undrop_undone(ns, database, claimed=claimed)
        if not isinstance(unadmitted, ConcurrentModificationError):
            raise
        why = f"the undrop of table {claimed.canonical} was refused"
        if undone:
            raise ConcurrentModificationError(f"{why} and the table is back in the trash: {unadmitted}") from unadmitted
        raise request_lease.LeftToTheCatalogError(f"{why}, and the table stands until the catalog settles its claim: {unadmitted}") from unadmitted


async def _undrop_undone(ns: LanceNamespace, database: Database, *, claimed: _ClaimedUndrop) -> bool:
    """Return a restored table to the trash. Answers whether that worked, and never raises."""
    try:
        await run_in_threadpool(native.call, ns, "deregister_table", DeregisterTableRequest(id=parse_identifier(claimed.canonical)))
        async with database.writing() as session:
            await trashing.withdraw_step(session, [claimed.table], step="undrop", by=claimed.by)
    except Exception as exc:  # noqa: BLE001 — what stopped the undrop is what the caller hears; the claim left standing is the catalog's to settle
        log.error("undrop_refused_not_undone", extra={"table": claimed.canonical, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return False
    return True


async def _answer_an_unclaimed_undrop(
    ns: LanceNamespace, database: Database, restoring: registering.DropToRestore, *, resolver: Resolver
) -> RegisterTableResponse:
    """Finish an undrop that an earlier request left half done, or say why the table could not be claimed.

    An earlier undrop is finished only once its lease has passed, since until then its own request may still undo it.

    Raises:
        TableNotFoundError: The table is no longer in the trash.
        ConcurrentModificationError: Another request is still working on the table, or its namespace changed.
        InvalidTableStateError: The recovery window ended, or the drop was final.
    """
    name = restoring.record.id
    async with database.reading() as session:
        record = await trash.get(session, restoring.uuid, kind="table")
        topmost = await trashing.topmost_of_undrop(session, record) if record is not None and record.owed_step == "undrop" else None
    if record is not None and topmost is not None and restoring.standing == restoring.uuid:
        await object_grants.require_undrop_admitted(ns, resolver, topmost)
        async with database.writing() as session:
            if await trashing.settle(session, record, restored=True):
                return RegisterTableResponse(location=record.location)
    if record is None:
        raise TableNotFoundError(f"no recoverable drop for table: {name}. An undrop restored it, or the purge has already reclaimed its bytes.")
    if record.owed_step is not None:
        raise ConcurrentModificationError(f"cannot undrop {name}: a {record.owed_step} of this table is still settling; retry shortly")
    trash_doors.require_restorable(record, name=name)
    raise ConcurrentModificationError(f"cannot undrop {name}: it changed while this request was being served; retry")


async def _the_drop_to_restore(ns: LanceNamespace, resolver: Resolver, *, segments: list[str], canonical: str) -> registering.DropToRestore:
    """The dropped table an undrop restores.

    Raises:
        TableNotFoundError: The trash holds no table of this name.
        TableAlreadyExistsError: Another table holds the name.
    """
    trashed = await resolver.admitted_trash("table", segments)
    if not trashed:
        raise TableNotFoundError(
            f"no recoverable drop for table: {canonical}. Either it was never dropped recoverably "
            "(the grace period was off), or the purge has already reclaimed its bytes."
        )
    record = trash_doors.the_one_named(trashed, kind="table", name=canonical, act="undrop")
    if record.owed_step != "undrop":
        trash_doors.require_restorable(record, name=canonical)
    standing = await resolver.table(segments, ns=ns)
    if standing.location is not None and standing.uuid != record.uuid:
        raise TableAlreadyExistsError(f"cannot undrop {canonical}: another table holds the name now; rename or drop it first")
    trash_doors.require_its_own_parent(record, standing=await resolver.namespace_uuid(segments[:-1]), name=canonical)
    return registering.DropToRestore(record=record, uuid=record.uuid, standing=standing.uuid if standing.location is not None else None)


@management_router.post("/{id}/protection", response_model_exclude_none=True)
async def set_table_protection(
    *,
    id: str,  # noqa: ARG001
    body: SetProtectionRequest,
    table: ResolvedTableDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
) -> ProtectionResponse:
    """Protect a table from being dropped, or stop protecting it.

    Requires `can_set_protection` on the table. While it is protected, dropping, deregistering or renaming it is refused
    with 409 unless the request sends `force=true`. It can still be written to. The table gets no new version. Protecting
    it is refused with 409 while it is being dropped or deregistered.
    """
    canonical = fga_ids.canonical_object_id(table.segments)
    table_uuid = table.require_uuid()
    # Built before the transaction opens, since it reads the store.
    event = await control.named(
        CatalogControlEvent(
            action="table_protected" if body.protected else "table_unprotected",
            object_type="table",
            object_id=fga_ids.table_object(table_uuid),
            object_name=canonical,
            actor=actor_of(token),
            extra={},
        )
    )
    await protections.change_announced(
        database, control, table_uuid, event=event, kind="table", change=ProtectionChange(protected=body.protected, by=record_actor_of(token))
    )
    return ProtectionResponse(id=canonical, protected=body.protected)


@spec_router.post("/{id}/rename", response_model_exclude_none=True)
async def rename_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    body: RenameTableRequest,
    ns: NamespaceDep,
    table: ResolvedTableDep,
    so: StorageOptionsDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    uuids: ObjectUuidsDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    root: NamespaceRootDep,
    force: RaskFlag = False,
) -> RenameTableResponse:
    """Rename a table, or move it to another namespace of its warehouse.

    No data is copied, so it takes the same time for any size. The table keeps its versions, its own grants and its records,
    and after a move it inherits access from its new namespace. Within its namespace this requires `can_drop` on the table
    and `can_create_table` on the namespace. A move requires `can_move` on the table and `can_accept_moved_table` on the
    destination, which in a namespace with managed access take the right to grant.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request, another destination included.

    Refused with 400 when the destination is in another warehouse, 404 when the table or the destination namespace does
    not exist or the caller cannot see it (403 where the caller sees nothing above it), and 409 when the new name is
    taken, while the table is protected, unless `force=true`, or when another request is moving the table or dropping the
    destination.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    new_segments = rename_destination(segments, body.new_namespace_id, body.new_table_name)
    source = fga_ids.canonical_object_id(segments)
    converge = await keyed.begin(
        target=f"{source} -> {fga_ids.canonical_object_id(new_segments)}", captured=idem.capture(source, _resolved_object(table)), takeover=announcer.landed
    )
    if converge.replay is not None:
        return RenameTableResponse.model_validate(converge.replay.body)

    # Whoever addresses the table by its old name loses it, so protection stops a rename too.
    await hierarchy.require_table_unprotected(database, table, force=force)
    await hierarchy.require_parent_exists(resolver, new_segments, ns=ns)
    renamed = fga_ids.table_object(table.require_uuid())
    reparent = await object_grants.parent_edge_mover(context, resolver=resolver, obj=renamed, source=segments, destination=new_segments)
    destination_ids = await uuids.table(new_segments, uuid=table.uuid)
    named = NameResolves(segments=new_segments, uuid=table.require_uuid())
    moved = _marker(
        announcer, context.token, named, segments=new_segments, operation=RENAME_TABLE, uuids=destination_ids, source_uri=table.location, renamed_from=segments
    )
    moved_event = _table_event(
        context.token,
        named,
        action="table_renamed",
        table_uuid=table.require_uuid(),
        name=fga_ids.canonical_object_id(new_segments),
        extra={"from": fga_ids.canonical_object_id(segments), "to": fga_ids.canonical_object_id(new_segments)},
        named_by=destination_ids,
    )
    await converge.intend([named], RenameTableResponse())
    async with announcer.announcing(door="rename_table", target=renamed, announcements=[moved, moved_event]) as filing:
        await run_in_threadpool(
            partial(
                rename.rename_table,
                ns,
                table,
                body.new_table_name,
                new_namespace_id=body.new_namespace_id,
                so=so,
                database=database,
                root=root,
                force=force,
                reparent=reparent,
                admitted=partial(anyio.from_thread.run, partial(_require_destination_admits, ns, resolver=resolver, segments=new_segments)),
            )
        )
        await filing.send(moved)
        await filing.send(moved_event)
    response = RenameTableResponse()
    await converge.remember(200, response)
    return response


async def _require_destination_admits(ns: LanceNamespace, *, resolver: Resolver, segments: list[str]) -> None:
    """Refuse a rename into a namespace that was replaced since it was authorized, or is being dropped.

    Asked once the new name is registered, since a drop that looked at the namespace before then would miss this one.

    Raises:
        ConcurrentModificationError: The namespace changed, or it is being dropped.
    """
    await object_grants.require_parent_as_authorized(ns, resolver=resolver, resource="table", segments=segments)


@spec_router.post("/{id}/restore", response_model_exclude_none=True)
async def restore_table(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    body: RestoreTableRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    token: CurrentToken,
    emitter: LineageEmitterDep,
    uuids: ObjectUuidsDep,
) -> RestoreTableResponse:
    """Return a table to an earlier version.

    Requires `can_restore` on the table. This commits a new version that holds the data of the earlier one, and keeps the
    versions between them. `branch` restores a branch, and main is left as it is.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request, and with 409 when it is not known whether the
    first attempt finished: look at the table's versions, then use a new key.

    Refused with 404 when the branch or the version does not exist, and when the table does not or the caller cannot see
    it (403 where the caller sees nothing above it).
    """
    converge = await keyed.begin(target=fga_ids.canonical_object_id(parse_identifier(id)), takeover="unknown")
    if converge.replay is not None:
        return RestoreTableResponse.model_validate(converge.replay.body)

    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    response, readback = await run_in_threadpool(partial(writes.restore, table, so, body, transaction_properties=lineage_deps.door_stamp(token, RESTORE_TABLE)))
    await lineage_deps.emit_committed_write(
        emitter,
        segments,
        table=table,
        token=token,
        operation=RESTORE_TABLE,
        uuids=uuids,
        readback=readback,
        branch=body.branch,
    )
    await converge.remember(200, response)
    return response


@spec_router.post("/{id}/stats", response_model_exclude_none=True)
def get_table_stats(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    body: GetTableStatsRequest | None = None,
) -> GetTableStatsResponse:
    """Read a table's row count, size, fragments and indexes.

    Requires `can_get_metadata` on the table. The numbers are of main's latest version. A branch other than main is refused
    with 406.
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    branch = body.branch if body else None
    req = GetTableStatsRequest(id=segments, branch=branch)
    reads.refuse_a_branch_this_door_cannot_honour(branch, door="get_table_stats")
    # Refuses a table that names a location the catalog did not approve. Lance opens the table again to read it, which is
    # safe because no commit can add such a location in between.
    table.open(so)
    return cast("GetTableStatsResponse", table.read_natively("get_table_stats", req))  # typed by the method's name
