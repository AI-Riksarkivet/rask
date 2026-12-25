"""The endpoints that create, list, drop, restore and protect namespaces."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from functools import partial
from typing import cast
from uuid import uuid4

from fastapi import APIRouter, Response
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    CreateNamespaceRequest,
    CreateNamespaceResponse,
    DeregisterTableRequest,
    DescribeNamespaceRequest,
    DescribeNamespaceResponse,
    DropNamespaceRequest,
    DropNamespaceResponse,
    InternalError,
    InvalidInputError,
    LanceNamespace,
    LanceNamespaceError,
    ListNamespacesResponse,
    ListTablesResponse,
    NamespaceAlreadyExistsError,
    NamespaceExistsRequest,
    NamespaceNotEmptyError,
    NamespaceNotFoundError,
    PermissionDeniedError,
    RegisterTableRequest,
    ServiceUnavailableError,
    TableAlreadyExistsError,
    TableNotFoundError,
)
from pydantic import BaseModel, ConfigDict, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api import idempotency as idem
from catalog.api import listings
from catalog.api.announcing import Announcer, AnnouncerDep, Filing
from catalog.api.authz import decisions, door_gates, hierarchy, object_grants, objects, visible_pages
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.authz.rungs import OVERRIDE_DESCENDANT_PROTECTION_RELATION, SKIP_RECOVERY_WINDOW_RELATION
from catalog.api.dependencies import (
    ControlEmitterDep,
    DatabaseDep,
    NamespaceDep,
    NamespaceRootDep,
    ObjectUuids,
    ObjectUuidsDep,
    Resolver,
    ResolverDep,
    SettingsDep,
    StorageOptionsDep,
    TrashedUuidQuery,
)
from catalog.api.pagination import ListingTokensDep, ListLimit
from catalog.api.rask_params import RaskFlag
from catalog.api.security import Caller, CurrentToken, actor_of, record_actor_of
from catalog.core import native, table_objects, write_judge
from catalog.core.config import Settings
from catalog.core.formats import reject_unsupported_properties
from catalog.core.identifiers import UUID_PROPERTY, parse_identifier, reconcile_body_id, with_minted_uuid
from catalog.core.lineage_emit import DROP_TABLE, REGISTER_TABLE
from catalog.core.modes import CreateMode, DropBehavior, DropMode
from catalog.core.namespace import warn_if_mixed_file_versions
from catalog.schemas import ProtectionResponse, SetProtectionRequest, TrashEntry
from catalog.services import namespace_fences, namespace_subtrees, object_uuids, protections, request_lease, table_claims, trash_doors, trashing, warehouses
from catalog.services.announcement_intents import (
    Announcement,
    ControlMessage,
    NameResolves,
    NamespaceCreated,
    NamespaceResolves,
    TrashedUnder,
    Unregistered,
    unidentified_table_deregistered,
)
from catalog.services.governed_object import Descendants, UnidentifiedTable
from catalog.services.registries import ProtectionChange
from catalog.services.tables import registering
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlUuids
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import trash
from lakehouse.records.trash import TrashRecord


log = logging.getLogger(__name__)

spec_router = APIRouter(prefix="/v1/namespace", tags=["namespace"])

#: The operations the Lance Namespace specification does not define.
management_router = APIRouter(prefix="/management/v1/namespace", tags=["namespace-management"])


@spec_router.post("/{id}/create", response_model_exclude_none=True)
async def create_namespace(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    body: CreateNamespaceRequest | None = None,
) -> CreateNamespaceResponse:
    """Create a namespace.

    Requires `can_create_namespace` on the warehouse or namespace it is created in; the caller becomes its owner. `mode`
    says what happens when the namespace exists: `Create`, the default, is refused with 409, `ExistOk` keeps it unchanged
    and grants the caller nothing, and `Overwrite`, which needs `can_delete` on the namespace, drops it when it is empty and
    creates a new one.

    The property `rask.requires_run` set to `true` makes every write that adds data beneath the namespace name its run. Only
    an administrator of the project may declare it, only when the namespace is created, or remove it with an `Overwrite`.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 400 when the name, `mode` or a property is not valid or the namespace would be nested too deep, 404
    when the parent does not exist or the caller cannot see it (403 where the caller sees nothing above it), and 409 when
    an `Overwrite` finds the namespace holding something, protected, or with dropped objects that could still be restored
    into it. Refused with 409 (code 14), to be sent again, while the parent, or the namespace an `Overwrite` replaces, is
    being dropped.
    """
    # A namespace's properties can set the format of the tables created in it.
    reject_unsupported_properties(body.properties if body else None)
    declared = write_judge.declares_requires_run(body.properties if body else None)
    create_mode = CreateMode.parse(body.mode if body else None)
    segments = parse_identifier(id)
    hierarchy.require_namespace_depth(segments)
    converge = await keyed.begin(target=fga_ids.canonical_object_id(segments), takeover=announcer.landed)
    if converge.replay is not None:
        return CreateNamespaceResponse.model_validate(converge.replay.body)
    req = body or CreateNamespaceRequest()
    req.id = reconcile_body_id(segments, req.id)
    req.properties = with_minted_uuid(req.properties)
    minted = req.properties[UUID_PROPERTY]
    await _judge_run_rule_declaration(ns, context, resolver=resolver, segments=segments, declared=declared, mode=create_mode)
    create = _NamespaceCreate(ns=ns, context=context, database=database, announcer=announcer, resolver=resolver, segments=segments, minted=minted)
    created_event = await _namespace_created(context, resolver=resolver, segments=segments, minted=minted, req=req)
    await converge.intend([created_event.evidence], CreateNamespaceResponse(properties=req.properties))
    # Filed before the grants: the grant repair deletes grants on a uuid no namespace holds unless a create has filed it.
    async with announcer.announcing(door="create_namespace", target=fga_ids.namespace_object(minted), announcements=[created_event]) as filing:
        # Granted before the namespace exists, so none ever stands without an owner. The grants name the uuid minted here, so
        # they give nothing on a namespace that already holds the name.
        await object_grants.seed_namespace_before_write(context, resolver=resolver, segments=segments, uuid=minted)
        created = await _create_in_its_mode(create, req, create_mode)
        response = created.response
        if created.kept_existing:
            # The kept namespace may be another caller's: nothing is granted on it and no creation is announced.
            await object_grants.take_back_seed(context, segments=segments, uuid=minted, reason="not_kept", resource="namespace")
            if declared and (response.properties or {}).get(write_judge.REQUIRES_RUN_PROPERTY) != write_judge.REQUIRED:
                # The rule is declared only at create (ADR 0211), so a 200 here would hide that it was ignored.
                raise NamespaceAlreadyExistsError(
                    f"namespace {id!r} already exists without {write_judge.REQUIRES_RUN_PROPERTY}; the rule is declared once, at create"
                )
            await converge.remember(200, response)
            return response
        await _require_parent_or_drop(create)
        await _link_and_announce(create, filing, created_event)
    await converge.remember(200, response)
    return response


async def _link_and_announce(create: _NamespaceCreate, filing: Filing, created: Announcement) -> None:
    """Write the new namespace's `child` edge, then send its event. While the edge is missing both are left to the relay."""
    if await object_grants.name_namespace_child(create.context, resolver=create.resolver, segments=create.segments, uuid=create.minted):
        await filing.send(created)
    else:
        filing.leave_to_the_relay(created)


async def _namespace_created(context: AuthzContext, *, resolver: Resolver, segments: list[str], minted: str, req: CreateNamespaceRequest) -> Announcement:
    """The `namespace_created` event a create files before it writes.

    The create has landed once its name resolves to the uuid it minted, under the parent it was authorized on.
    """
    arrived = NamespaceCreated(
        segments=segments,
        uuid=minted,
        parent=await objects.parent_now(resolver, context.settings, segments),
        actor=context.token.subject if context.token is not None else "",
    )
    event = CatalogControlEvent(
        action="namespace_created",
        object_type="namespace",
        object_id=fga_ids.namespace_object(minted),
        object_name=fga_ids.canonical_object_id(segments),
        actor=actor_of(context.token),
        extra={"mode": req.mode, "properties": req.properties},
    )
    return Announcement(evidence=arrived, message=ControlMessage(event=event))


class _NamespaceCreate(BaseModel):
    """What the steps of one namespace create share."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    ns: SkipValidation[LanceNamespace]
    context: AuthzContext
    database: SkipValidation[Database]
    announcer: SkipValidation[Announcer]
    resolver: SkipValidation[Resolver]
    segments: list[str]
    #: The uuid the request made for the new namespace.
    minted: str


class _NamespaceCreated(BaseModel):
    """A create's answer, and whether an `ExistOk` kept a namespace already there."""

    model_config = ConfigDict(frozen=True)

    response: CreateNamespaceResponse
    kept_existing: bool


async def _create_in_its_mode(create: _NamespaceCreate, req: CreateNamespaceRequest, create_mode: CreateMode) -> _NamespaceCreated:
    """Create the namespace as its mode says; a failure takes back its grants unless the namespace stands."""
    try:
        if create_mode is CreateMode.EXIST_OK:
            response, kept_existing = await create_or_keep_namespace(create.ns, create.segments, req)
        elif create_mode is CreateMode.OVERWRITE:
            response, kept_existing = await _create_or_replace_empty_namespace(create, req), False
        else:
            response, kept_existing = await create_afresh(create.ns, req), False
    except Exception:
        await object_grants.take_back_unless_namespace_stands(
            create.ns,
            create.context,
            segments=create.segments,
            uuid=create.minted,
            reason="not_written",
        )
        raise
    return _NamespaceCreated(response=response, kept_existing=kept_existing)


async def _require_parent_or_drop(create: _NamespaceCreate) -> None:
    """Undo and refuse a create whose parent was replaced since it was authorized, or is being dropped."""

    async def undo() -> None:
        # Lance drops by name alone, and another request may have replaced this namespace under it.
        if await run_in_threadpool(object_uuids.resolve_namespace_uuid, create.ns, create.segments) != create.minted:
            return
        fence = uuid4().hex
        # Without the database the drop goes on: a create in this namespace cannot look for a fence then, and undoes itself.
        with suppress(ServiceUnavailableError):
            await namespace_fences.raise_fence(create.database, create.minted, segments=create.segments, by=fence, force=True)
        try:
            await run_in_threadpool(native.call, create.ns, "drop_namespace", DropNamespaceRequest(id=create.segments))
        finally:
            await _lower_the_fence(create.database, create.minted, by=fence)

    try:
        await object_grants.require_parent_as_authorized(create.ns, resolver=create.resolver, resource="namespace", segments=create.segments)
    except Exception:
        # The undo drops the namespace only while it is empty, so it destroys nobody's data.
        await object_grants.undo_a_create_whose_parent_is_unread(
            create.context,
            resource="namespace",
            segments=create.segments,
            uuid=create.minted,
            undo=undo,
            remedy="drop it before retrying",
        )
        raise


async def create_afresh(ns: LanceNamespace, req: CreateNamespaceRequest) -> CreateNamespaceResponse:
    """Create a namespace that must not exist yet.

    The request's mode is not passed on. Lance (pylance 15.0.0) answers an `ExistOk` that kept a namespace exactly as one
    that created it, and the caller would then be granted roles on another's namespace.

    Raises:
        NamespaceAlreadyExistsError: The namespace exists.
    """
    created = await run_in_threadpool(native.call, ns, "create_namespace", req.model_copy(update={"mode": None}))
    return cast("CreateNamespaceResponse", created)  # typed by the method's name


async def create_or_keep_namespace(ns: LanceNamespace, segments: list[str], req: CreateNamespaceRequest) -> tuple[CreateNamespaceResponse, bool]:
    """Create the namespace or keep the one already there; the answer, with the kept one's own properties, and whether it was kept."""
    # Whether it exists is not asked first: another caller could create it between the question and the create.
    try:
        return await create_afresh(ns, req), False
    except NamespaceAlreadyExistsError:
        described = await run_in_threadpool(native.call, ns, "describe_namespace", DescribeNamespaceRequest(id=segments))
        return CreateNamespaceResponse(properties=getattr(described, "properties", None)), True


async def _forget_namespace(context: AuthzContext, database: Database, *, namespace_uuid: str | None) -> None:
    """Remove a dropped namespace's records and grants, and those of children an earlier attempt removed. Safe to repeat."""
    async for _ in object_grants.end_removed_subtree(context, database=database, root_uuid=namespace_uuid, removed=[]):
        pass


async def _judge_run_rule_declaration(
    ns: LanceNamespace,
    context: AuthzContext,
    *,
    resolver: Resolver,
    segments: list[str],
    declared: bool,
    mode: CreateMode,
) -> None:
    """Refuse a create that declares the run rule, or an `Overwrite` that would remove it, unless an administrator asks.

    Raises:
        PermissionDeniedError: The caller administers neither the project nor, where no project owns the namespace, the
            catalog.
    """
    replaced = await write_judge.declared_on(partial(resolver.namespace_properties, ns=ns), segments) if mode is CreateMode.OVERWRITE else False
    if not declared and not replaced:
        return
    project = await resolver.project_of(segments[0])
    await door_gates.require_run_rule_authority(context, project=project)


async def _require_nothing_restorable(context: AuthzContext, database: Database, *, dropped: objects.GovernedObject, ended: list[str]) -> None:
    """Refuse ending namespaces that objects in the trash could still be restored into, unless the caller may skip the recovery window.

    An object is restored only into the namespace it was dropped from. `ended` holds the uuids of the namespaces that go with
    `dropped`.

    Raises:
        HeldInTrashError: Such objects are in the trash, named in `holds`; nothing changed.
    """
    canonical = fga_ids.canonical_object_id(dropped.segments)
    ending = {dropped.uuid, *ended}
    async with database.reading() as session:
        trashed = await trash.under(session, canonical)
    waiting = [each.id for each in trashed if each.namespace_uuid in ending and each.is_restorable]
    if not waiting:
        return
    try:
        await door_gates.require_relation(context, relation=SKIP_RECOVERY_WINDOW_RELATION, obj=dropped.fga_object(), label=canonical)
    except PermissionDeniedError as exc:
        raise hierarchy.HeldInTrashError(
            f"namespace {canonical!r} is where {len(waiting)} dropped object(s) in the trash would be restored: undrop them first, or drop the "
            "namespace with behavior=Cascade under a grace period, which keeps it restorable too",
            holds=waiting,
        ) from exc


async def _create_or_replace_empty_namespace(create: _NamespaceCreate, req: CreateNamespaceRequest) -> CreateNamespaceResponse:
    """Create the namespace, dropping an empty one that holds the name under the same checks as the drop endpoint.

    Raises:
        NamespaceNotEmptyError: The standing namespace holds something, or is protected.
        HeldInTrashError: Objects in the trash could still be restored into it.
        NamespaceAlreadyExistsError: Another request created the name after the drop.
    """
    ns, context, database, segments = create.ns, create.context, create.database, create.segments
    try:
        return await create_afresh(ns, req)
    except NamespaceAlreadyExistsError:
        pass
    canonical = fga_ids.canonical_object_id(segments)
    replaced = await objects.identify_namespace(create.resolver, ns, segments)
    await door_gates.require_relation(context, relation="can_delete", obj=replaced.fga_object(), label=fga_ids.addressed_object("namespace", canonical))
    fence = uuid4().hex
    try:
        await namespace_fences.raise_fence(database, replaced.uuid, segments=segments, by=fence, force=False)
        await _drop_the_empty(create, replaced)
    finally:
        await _lower_the_fence(database, replaced.uuid, by=fence)
    return await create_afresh(ns, req)


async def _drop_the_empty(create: _NamespaceCreate, replaced: objects.GovernedObject) -> None:
    """Drop and announce the empty namespace an `Overwrite` replaces. The caller holds its fence.

    Raises:
        NamespaceNotEmptyError: The namespace holds something.
        HeldInTrashError: Objects in the trash could still be restored into it.
    """
    ns, context, database, segments = create.ns, create.context, create.database, create.segments
    canonical = fga_ids.canonical_object_id(segments)
    _, tables = await namespace_subtrees.drain_tables(ns, segments)
    _, children = await namespace_subtrees.drain_namespaces(ns, segments)
    if tables or children:
        raise NamespaceNotEmptyError(
            f"cannot overwrite namespace '{canonical}': Overwrite drops only an empty namespace, and it holds "
            f"tables {tables} and namespaces {children}. Drop or move them first, or drop the namespace with behavior=Cascade."
        )
    await _require_nothing_restorable(context, database, dropped=replaced, ended=[])
    dropped = CatalogControlEvent(
        action="namespace_dropped",
        object_type="namespace",
        object_id=replaced.fga_object(),
        object_name=canonical,
        actor=actor_of(context.token),
        extra={"cascade": False, "recoverable": False, "descendants_revoked": 0},
    )
    gone = Announcement(evidence=NamespaceResolves(segments=segments, uuid=replaced.uuid, held=False), message=ControlMessage(event=dropped))
    await hierarchy.require_namespace_as_identified(ns, replaced)
    async with create.announcer.announcing(door="create_namespace", target=replaced.fga_object(), announcements=[gone]) as filing:
        # Lance itself refuses the drop if a create that met no fence recorded its object since the listing.
        await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))
        await _forget_namespace(context, database, namespace_uuid=replaced.uuid)
        await filing.send(gone)


@spec_router.get("/{id}/list", response_model_exclude_none=True)
async def list_namespaces(
    *,
    id: str,
    ns: NamespaceDep,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    root: NamespaceRootDep,
    tokens: ListingTokensDep,
    limit: ListLimit,
    page_token: str | None = None,
) -> ListNamespacesResponse:
    """List the namespaces directly inside a namespace, or the warehouses at the root.

    Requires `can_get_metadata` on the namespace. Only the namespaces the caller holds `can_get_metadata` on are answered,
    in name order. A page may be short, or empty, while more namespaces follow: read on while the answer has a `page_token`.
    """
    segments = parse_identifier(id)
    listing = f"namespaces of {id}"
    begin = tokens.read(listing, page_token, str)
    authz = decisions.authorization(context)
    if not segments:
        # Refusing a warehouse makes OpenFGA walk everything in it: with 101 warehouses of 20 tables each, a caller who sees
        # one waited 4.4 s (p99, under load). So OpenFGA first lists the caller's warehouses from their own grants.
        estate = context.settings.estate_warehouse
        seen = await visible_pages.seen_by(authz, context, "warehouse")
        among = None if seen is None else {fga_ids.warehouse_id(obj) for obj in seen}

        async def fetch(after: str | None, size: int) -> list[tuple[str, list[str]]]:
            async with database.reading() as session:
                return [(name, [name]) for name in await warehouses.served_ids_after(session, estate=estate, after=after, limit=size, among=among)]

        # A warehouse's object is its id, so resolving one asks nothing of the store.
        judged_on = partial(objects.listed_namespaces, resolver, {})
        namespaces, last = await visible_pages.authorized_names(authz, fetch=fetch, objects_of=judged_on, after=begin, limit=limit)
        return ListNamespacesResponse(namespaces=namespaces, page_token=tokens.seal(listing, last))
    response, names = await namespace_subtrees.drain_namespaces(ns, segments)
    uuids: dict[str, str] = {}
    if authz is not None and names:
        # Read after the names, so that a name given to another namespace meanwhile is judged on the one it holds.
        uuids = await run_in_threadpool(namespace_subtrees.recorded_uuids, root, context.settings.storage_options())
    response.namespaces, last = await visible_pages.authorized_names(
        authz,
        fetch=visible_pages.in_hand([(name, [*segments, name]) for name in names]),
        objects_of=partial(objects.listed_namespaces, resolver, uuids),
        after=begin,
        limit=limit,
    )
    response.page_token = tokens.seal(listing, last)
    return response


async def _standing_properties(ns: LanceNamespace, resolver: Resolver, segments: list[str]) -> dict[str, str]:
    """The properties of the namespace `segments`, empty when none is set.

    Raises:
        NamespaceNotFoundError: No namespace has the name. The backend words the refusal.
    """
    if (properties := await resolver.namespace_properties(segments, ns=ns)) is not None:
        return properties
    answered = await run_in_threadpool(native.call, ns, "describe_namespace", DescribeNamespaceRequest(id=segments))
    return cast("DescribeNamespaceResponse", answered).properties or {}  # typed by the method's name


@spec_router.post("/{id}/describe", response_model_exclude_none=True)
async def describe_namespace(*, id: str, ns: NamespaceDep, resolver: ResolverDep, body: DescribeNamespaceRequest | None = None) -> DescribeNamespaceResponse:
    """Return a namespace's properties.

    Requires `can_get_metadata` on the namespace. Refused with 404 when it does not exist.
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    return DescribeNamespaceResponse(properties=await _standing_properties(ns, resolver, segments))


@spec_router.post("/{id}/drop", response_model_exclude_none=True)
async def drop_namespace(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    context: AuthzContextDep,
    database: DatabaseDep,
    announcer: AnnouncerDep,
    uuids: ObjectUuidsDep,
    resolver: ResolverDep,
    body: DropNamespaceRequest | None = None,
    force: RaskFlag = False,
    purge: RaskFlag = False,
) -> DropNamespaceResponse:
    """Drop a namespace, and with `behavior` `Cascade` everything in it.

    Requires `can_delete` on the namespace. `behavior` is `Restrict`, the default, which drops only an empty namespace,
    or `Cascade`.

    A caller who can see a namespace or the warehouse above the name is refused with 404 when the namespace does not exist,
    and with `mode` `Skip` is answered success instead, and nothing is dropped. A namespace that exists and that the caller
    cannot see is answered the same, so to learn that a namespace is gone, look for it. A caller who sees nothing above the
    name is refused with 403 either way.

    Where the warehouse has a recovery window, a `Cascade` can be undone until it ends: the namespace and all it held go to
    the trash, and `transaction_id` names each table's later deletion. `purge=true` deletes them now and needs
    `can_skip_recovery_window` on the namespace. A `Cascade` that fails part way leaves what it had not reached; send it
    again to finish.

    A namespace that is protected, or whose `Cascade` would reach something protected, is refused with 409, the object
    named as `protected`, unless `force=true`, which for what is inside it needs `can_override_descendant_protection` on
    the namespace.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request, and with 409 when it is not known whether the
    first attempt finished: look at the namespace, then use a new key.

    Also refused with 403 at the root, and with 409 (code 3) when a `Restrict` finds the namespace not empty, or when
    dropped objects could still be restored into a namespace this drop ends for good. `holds` names those objects.
    Restore them first, or hold `can_skip_recovery_window`. Refused with 409 (code 14), to be sent again, while another
    request is dropping the namespace, and for about 15 minutes after one that stopped before it was done. A drop that
    can be undone is refused the same way while a namespace above this one, or one inside it, is being dropped.
    """
    segments = parse_identifier(id)
    if not segments:
        raise InvalidInputError("the root namespace cannot be dropped")
    req = body or DropNamespaceRequest()
    drop_mode = DropMode.parse(req.mode)
    cascade = DropBehavior.parse(req.behavior) is DropBehavior.CASCADE
    req.id = reconcile_body_id(segments, req.id)
    # A resend cannot tell this namespace from one created under the name since, which a cascade would remove, so where the
    # first attempt was lost its outcome is answered as unknown.
    converge = await keyed.begin(target=fga_ids.canonical_object_id(segments), takeover="unknown")
    if converge.replay is not None:
        return DropNamespaceResponse.model_validate(converge.replay.body)
    target = _DropTarget(segments=segments, cascade=cascade, drop_mode=drop_mode, purge=purge, force=force, fence=uuid4().hex)
    try:
        return await _drop(ns, target, req, context=context, database=database, announcer=announcer, uuids=uuids, resolver=resolver, converge=converge)
    finally:
        with suppress(LanceNamespaceError):
            fenced = await resolver.namespace_uuid(segments, ns=ns)
            if fenced is not None:
                await _lower_the_fence(database, fenced, by=target.fence)


async def _lower_the_fence(database: Database, namespace_uuid: str, *, by: str) -> None:
    """Lower the fence a drop raised, whatever it came to; if the database does not answer, the fence expires by itself."""
    with suppress(LanceNamespaceError):
        await namespace_fences.lower(database, namespace_uuid, by=by)


async def _drop(
    ns: LanceNamespace,
    target: _DropTarget,
    req: DropNamespaceRequest,
    *,
    context: AuthzContext,
    database: Database,
    announcer: Announcer,
    uuids: ObjectUuids,
    resolver: Resolver,
    converge: idem.Converge,
) -> DropNamespaceResponse:
    """Drop the namespace and record the answer under the caller's key."""
    identified = await _identify_the_drop(
        ns,
        target,
        resolver=resolver,
        context=context,
        database=database,
        converge=converge,
    )
    if isinstance(identified, DropNamespaceResponse):
        return identified
    plan = await _plan_the_drop(
        identified, resolver=resolver, uuids=uuids, settings=context.settings, database=database, announcer=announcer, token=context.token
    )
    async with announcer.announcing(
        door="drop_namespace", target=identified.dropped.fga_object(), announcements=[*plan.dropped_tables.values(), plan.dropped_namespace]
    ) as filing:
        if plan.recoverable:
            # A refusal before anything is marked dropped withdraws the filed events; past that the catalog completes the drop.
            async with filing.changing():
                removal = await _trash_the_cascade(ns, plan, settings=context.settings, database=database, filing=filing)
            await converge.remember(200, removal.response)
            return removal.response
        if target.cascade:
            # Lance's directory namespace cannot cascade. Each table is announced as it goes, since a retry after a failure
            # lists only what is left.
            removal = await _destroy_announcing_each_table(ns, plan, settings=context.settings, database=database, filing=filing, fence=target.fence)
        else:
            restricted = await _drop_restrict(ns, req, drop_mode=target.drop_mode, converge=converge)
            if restricted.skipped:
                return restricted.response
            removal = _CascadeRemoval(response=restricted.response, removed_tables=frozenset())
        removed = [item for item in identified.descendants if item.kind == "namespace" or tuple(item.segments) in removal.removed_tables]
        await _end_what_a_destroying_drop_removed(plan, removed, context=context, database=database)
        # The filed event under its own id, with the count now known.
        counted = plan.planned.model_copy(update={"extra": {**plan.planned.extra, "descendants_revoked": len(removed)}})
        await filing.send(plan.dropped_namespace.model_copy(update={"message": ControlMessage(event=counted)}))
    await converge.remember(200, removal.response)
    return removal.response


class _DropTarget(BaseModel):
    """What a drop request asks of the namespace it names."""

    model_config = ConfigDict(frozen=True)

    segments: list[str]
    cascade: bool
    drop_mode: DropMode
    purge: bool
    force: bool
    #: The id this request raises and lowers its fence under.
    fence: str


class _IdentifiedDrop(BaseModel):
    """The namespace a drop names, and what a cascade removes with it."""

    model_config = ConfigDict(frozen=True)

    target: _DropTarget
    dropped: objects.GovernedObject
    descendants: list[objects.GovernedObject]
    #: Tables with no uuid: a cascade detaches each, and the trash keeps none.
    unidentified: list[UnidentifiedTable]


class _DropPlan(BaseModel):
    """What a drop announces, and whether the trash keeps what it removes."""

    model_config = ConfigDict(frozen=True)

    drop: _IdentifiedDrop
    own: ControlUuids
    grace: float
    recoverable: bool
    cascade: namespace_subtrees.Cascade
    dropped_tables: dict[tuple[str, ...], Announcement]
    planned: CatalogControlEvent
    dropped_namespace: Announcement


async def _identify_the_drop(
    ns: LanceNamespace, target: _DropTarget, *, resolver: Resolver, context: AuthzContext, database: Database, converge: idem.Converge
) -> _IdentifiedDrop | DropNamespaceResponse:
    """Find what the drop removes and refuse it, before anything changes, where it is protected or the caller lacks a permission it needs.

    Returns:
        What to drop, or the answer to give when the namespace does not exist and the mode is `Skip`.

    Raises:
        NamespaceNotFoundError: The namespace does not exist and the mode is `Fail`.
        NamespaceNotEmptyError: The namespace or something in it is protected, and `force` is not set.
        HeldInTrashError: Objects in the trash could still be restored into what this drop ends.
        PermissionDeniedError: `purge` or `force` needs a permission the caller lacks.
    """
    try:
        dropped = await objects.identify_namespace(resolver, ns, target.segments)
    except NamespaceNotFoundError:
        if target.drop_mode is not DropMode.SKIP:
            raise
        return await _skipped(converge)
    # Fenced before anybody looks at what the namespace holds: a create that lands after that meets the fence and is undone.
    await namespace_fences.raise_fence(database, dropped.uuid, segments=target.segments, by=target.fence, force=target.force)
    listed = Descendants(identified=[], unidentified=[])
    recoverable = False
    if target.cascade:
        try:
            listed = await objects.identify_descendants(ns, database, await run_in_threadpool(namespace_subtrees.collect_descendants, ns, target.segments))
        except NamespaceNotFoundError:
            if target.drop_mode is not DropMode.SKIP:
                raise
            return await _skipped(converge)
        await hierarchy.require_descendants_unprotected(database, listed.identified, force=target.force)
        canonical = fga_ids.canonical_object_id(target.segments)
        if target.force and await hierarchy.protected_descendants(database, listed.identified):
            await door_gates.require_relation(context, relation=OVERRIDE_DESCENDANT_PROTECTION_RELATION, obj=dropped.fga_object(), label=canonical)
        graced = await trash_doors.drop_grace_days(database, context.settings, target.segments) > 0
        recoverable = graced and not target.purge
        if graced and target.purge:
            await door_gates.require_relation(context, relation=SKIP_RECOVERY_WINDOW_RELATION, obj=dropped.fga_object(), label=canonical)
    if not recoverable:
        await _require_nothing_restorable(context, database, dropped=dropped, ended=[item.uuid for item in listed.identified if item.kind == "namespace"])
    # Lance drops by name alone, so the name is checked once more, as late as possible, to still hold this namespace.
    await hierarchy.require_namespace_as_identified(ns, dropped)
    return _IdentifiedDrop(target=target, dropped=dropped, descendants=listed.identified, unidentified=listed.unidentified)


async def _skipped(converge: idem.Converge) -> DropNamespaceResponse:
    """Answer a `Skip` drop of a namespace that does not exist, recorded under the caller's key."""
    answer = DropNamespaceResponse()
    await converge.remember(200, answer)
    return answer


async def _plan_the_drop(
    drop: _IdentifiedDrop, *, resolver: Resolver, uuids: ObjectUuids, settings: Settings, database: Database, announcer: Announcer, token: Caller | None
) -> _DropPlan:
    """Decide how long the trash keeps the drop, and what it announces.

    The announcements are filed before anything is removed, so a drop that fails part way still announces what it removed.
    Each carries the evidence that its change landed. For a table destroyed for good that evidence is only that no name
    holds it, so if another request removed the table after this one died, this one's event is sent as well.
    """
    # Read while the objects still exist.
    own = await uuids.namespace(drop.target.segments)
    known = {tuple(item.segments): await uuids.table(item.segments, uuid=item.uuid) for item in drop.descendants if item.kind == "table"}
    grace = 0.0 if drop.target.purge or not drop.target.cascade else await trash_doors.drop_grace_days(database, settings, drop.target.segments)
    recoverable = grace > 0
    cascade = namespace_subtrees.Cascade(
        segments=drop.target.segments,
        root_uuid=drop.dropped.uuid,
        parent_uuid=own.namespace_uuid,
        above=await object_grants.namespaces_above(resolver, drop.target.segments) if recoverable else [],
        fence=drop.target.fence,
        drop=uuid4().hex,
        dropped_by=record_actor_of(token),
        grace_days=grace,
        force=drop.target.force,
    )
    dropped_tables = {
        tuple(item.segments): Announcement(
            evidence=TrashedUnder(uuid=item.uuid, attempt=cascade.drop)
            if recoverable
            else Unregistered(segments=item.segments, uuid=item.uuid, location=item.location),
            message=announcer.marker(
                item.segments,
                author=token.subject if token is not None else None,
                operation=DROP_TABLE,
                uuids=known.get(tuple(item.segments), DatasetUuids()),
            ),
        )
        for item in drop.descendants
        if item.kind == "table"
    }
    for table in drop.unidentified:
        dropped_tables[tuple(table.segments)] = unidentified_table_deregistered(table.segments, location=table.location, actor=actor_of(token))
    planned = CatalogControlEvent(
        action="namespace_dropped",
        object_type="namespace",
        object_id=drop.dropped.fga_object(),
        object_name=fga_ids.canonical_object_id(drop.target.segments),
        object_uuid=own.object_uuid,
        namespace_uuid=own.namespace_uuid,
        actor=actor_of(token),
        extra={"cascade": drop.target.cascade, "recoverable": recoverable, "descendants_revoked": 0 if recoverable else len(drop.descendants)},
    )
    dropped_namespace = Announcement(
        evidence=NamespaceResolves(segments=drop.target.segments, uuid=drop.dropped.uuid, held=False), message=ControlMessage(event=planned)
    )
    return _DropPlan(
        drop=drop,
        own=own,
        grace=grace,
        recoverable=recoverable,
        cascade=cascade,
        dropped_tables=dropped_tables,
        planned=planned,
        dropped_namespace=dropped_namespace,
    )


class _CascadeRemoval(BaseModel):
    """A cascade's answer, and the tables it removed; one that left before its turn is not among them."""

    model_config = ConfigDict(frozen=True)

    response: DropNamespaceResponse
    removed_tables: frozenset[tuple[str, ...]]


async def _trash_the_cascade(ns: LanceNamespace, plan: _DropPlan, *, settings: Settings, database: Database, filing: Filing) -> _CascadeRemoval:
    """Move a cascade's subtree to the trash and announce each table, then the namespace.

    A protection the cascade overrode stays set, so an undrop brings it back.
    """
    detached, unidentified, owed = await namespace_subtrees.trash_subtree(
        ns,
        settings,
        database,
        cascade=plan.cascade,
        descendants=plan.drop.descendants,
        owe=partial(filing.owe, announcement=plan.dropped_namespace),
        unidentified=plan.drop.unidentified,
    )
    for segments in [*(item.segments for item in detached), *(table.segments for table in unidentified)]:
        await filing.send(plan.dropped_tables[tuple(segments)])
    await filing.sent(owed)
    # The files are deleted later, which each transaction id lets the caller follow.
    response = DropNamespaceResponse(transaction_id=[fga_ids.canonical_object_id([*item.segments, item.uuid]) for item in detached] or None)
    return _CascadeRemoval(response=response, removed_tables=frozenset(tuple(item.segments) for item in detached))


async def _destroy_announcing_each_table(
    ns: LanceNamespace, plan: _DropPlan, *, settings: Settings, database: Database, filing: Filing, fence: str
) -> _CascadeRemoval:
    """Destroy a cascade's subtree from the bottom up, announcing each table as it goes.

    The fence is renewed after each table, since a create landing once it expired would be lost with the namespace.
    """
    removed_tables: set[tuple[str, ...]] = set()
    async for table in namespace_subtrees.destroy_subtree(
        ns, settings, database, cascade=plan.cascade, descendants=plan.drop.descendants, unidentified=plan.drop.unidentified
    ):
        removed_tables.add(tuple(table))
        await filing.send(plan.dropped_tables[tuple(table)])
        await namespace_fences.renew(database, plan.cascade.root_uuid, by=fence, segments=plan.cascade.segments)
    return _CascadeRemoval(response=DropNamespaceResponse(), removed_tables=frozenset(removed_tables))


class _RestrictDrop(BaseModel):
    """A `Restrict` drop's answer, and whether the namespace did not exist."""

    model_config = ConfigDict(frozen=True)

    response: DropNamespaceResponse
    skipped: bool


async def _drop_restrict(ns: LanceNamespace, req: DropNamespaceRequest, *, drop_mode: DropMode, converge: idem.Converge) -> _RestrictDrop:
    """Drop the namespace only if it is empty."""
    try:
        response = await run_in_threadpool(native.call, ns, "drop_namespace", req)
    except NamespaceNotFoundError:
        if drop_mode is not DropMode.SKIP:
            raise
        return _RestrictDrop(response=await _skipped(converge), skipped=True)
    return _RestrictDrop(response=response, skipped=False)


async def _end_what_a_destroying_drop_removed(plan: _DropPlan, removed: list[objects.GovernedObject], *, context: AuthzContext, database: Database) -> None:
    """Remove the records and grants of everything a drop destroyed, once the drop has committed.

    A drop the trash keeps does not come here: its owner needs the grants to undrop it.
    """
    async for _ in object_grants.end_removed_subtree(context, database=database, root_uuid=plan.drop.dropped.uuid, removed=removed):
        pass


@management_router.get("/{id}/tasks", response_model_exclude_none=True)
async def list_namespace_tasks(
    id: str,
    resolver: ResolverDep,
    uuid: TrashedUuidQuery = None,  # noqa: ARG001
) -> list[TrashEntry]:
    """List the dropped namespaces that held a name, with the time each can be restored until.

    Requires `can_get_metadata` on the dropped namespace. Several namespaces may have held the name, one after another; each
    entry's uuid tells them apart, and `uuid` narrows the answer to one.
    """
    return [trash_doors.entry(record) for record in await resolver.admitted_trash("namespace", parse_identifier(id))]


@management_router.post("/{id}/undrop", response_model_exclude_none=True)
async def undrop_namespace(
    *,
    id: str,
    keyed: idem.KeyedDoorDep,
    ns: NamespaceDep,
    root: NamespaceRootDep,
    settings: SettingsDep,
    database: DatabaseDep,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    uuid: TrashedUuidQuery = None,  # noqa: ARG001
) -> CreateNamespaceResponse:
    """Restore a dropped namespace and everything dropped with it.

    Requires `can_delete` on the dropped namespace. The namespace, the ones inside it and their tables come back under their
    old names with their data, grants and protection. When several dropped namespaces held the name, `uuid` says which.

    An undrop that fails part way keeps what it restored and leaves the rest in the trash, to be restored by undrops of its
    own, except where the parent changed while it ran: then all it restored goes back to the trash.

    Send an `Idempotency-Key` header holding a UUID to retry safely: the same request sent again under it is answered with
    the first response. The key is refused with 400 for any other request.

    Refused with 404 when no dropped namespace has the name or the caller can see none that had it (403 where the caller
    sees nothing above it); with 409 when its time to be restored has ended, when several held the
    name and `uuid` is missing (the answer lists them), when another object has taken the name of the namespace, of its
    parent or of something in it, or when a namespace above it is being dropped.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    converge = await keyed.begin(target=canonical, takeover=announcer.landed)
    if converge.replay is not None:
        return CreateNamespaceResponse.model_validate(converge.replay.body)
    restoring = await _the_drop_to_restore(resolver, segments=segments, canonical=canonical)
    record, root_uuid = restoring.record, restoring.root_uuid
    subtree = await _dropped_with(database, record, canonical=canonical)
    # A parent must exist before what it holds is created.
    namespace_records = sorted((r for r in subtree if r.kind == "namespace"), key=lambda r: r.id.count(CATALOG_DELIMITER))
    table_records = [r for r in subtree if r.kind == "table"]
    for t_rec in table_records:
        trash_doors.require_restorable(t_rec, name=t_rec.id)
    # Filed before anything is rebuilt, so an undrop that stops midway still announces each table it restored.
    restored_tables = _restored_table_markers(table_records, announcer, author=context.token.subject if context.token is not None else None)
    declared_only = sum(1 for t_rec in table_records if not t_rec.location)
    restored_namespace = Announcement(
        evidence=NamespaceResolves(segments=segments, uuid=root_uuid, held=True),
        message=ControlMessage(
            event=CatalogControlEvent(
                action="namespace_undropped",
                object_type="namespace",
                object_id=fga_ids.namespace_object(root_uuid),
                object_name=canonical,
                object_uuid=root_uuid,
                namespace_uuid=record.namespace_uuid,
                actor=actor_of(context.token),
                extra={"namespaces": len(namespace_records), "tables": len(table_records) - declared_only, "declared_only_skipped": declared_only},
            )
        ),
    )
    await converge.intend([restored_namespace.evidence], CreateNamespaceResponse(properties=record.properties))
    async with announcer.announcing(
        door="undrop_namespace", target=fga_ids.namespace_object(root_uuid), announcements=[*restored_tables.values(), restored_namespace]
    ) as filing:
        undrop = _Undrop(ns=ns, settings=settings, database=database, by=uuid4().hex, subtree=subtree)
        await undrop.claim(name=canonical)
        try:
            response = await undrop.rebuild_namespaces(namespace_records, canonical=canonical)
            registered = [restored async for restored in undrop.reregister_tables(table_records, root=root)]
            # Asked once the whole subtree is registered: a cascade above that raises its fence later then lists all of it.
            await undrop.require_admitted(resolver, record)
            for restored in registered:
                await filing.send(restored_tables[restored])
        except Exception:
            await undrop.end_part_way(resolver, record)
            raise
        # The caller is granted nothing: the drop kept every grant, so the owners are the ones from before it.
        owed = await undrop.finish(owe=partial(filing.owe, announcement=restored_namespace))
        await filing.sent(owed)
    await converge.remember(200, response)
    return response


async def _dropped_with(database: Database, record: TrashRecord, *, canonical: str) -> list[TrashRecord]:
    """The trash records of the namespace and of what the same cascade dropped inside it."""
    if record.cascade is None or record.drop is None:
        raise InternalError(f"the trashed namespace {canonical!r} names no cascade, so what was dropped with it cannot be found")
    async with database.reading() as session:
        dropped = await trash.of_cascade(session, record.cascade, drop=record.drop)
    prefix = canonical + CATALOG_DELIMITER
    return [r for r in dropped if r.id == canonical or r.id.startswith(prefix)]


class _DropToRestore(BaseModel):
    """The trash record an undrop restores, and the uuid the restored namespace keeps."""

    model_config = ConfigDict(frozen=True)

    record: TrashRecord
    root_uuid: str


async def _the_drop_to_restore(resolver: Resolver, *, segments: list[str], canonical: str) -> _DropToRestore:
    """The trash record to restore, once nothing refuses restoring it.

    Raises:
        NamespaceNotFoundError: No drop keeps a namespace of this name.
        InvalidTableStateError: Several do and the caller names none, its time has ended, or its parent was replaced.
        NamespaceAlreadyExistsError: Another namespace holds the name.
    """
    trashed = await resolver.admitted_trash("namespace", segments)
    if not trashed:
        raise NamespaceNotFoundError(f"no recoverable drop for namespace: {canonical}. The grace period may have expired, or the drop purged its subtree.")
    record = trash_doors.the_one_named(trashed, kind="namespace", name=canonical, act="undrop")
    trash_doors.require_restorable(record, name=canonical)
    root_uuid = record.uuid
    standing = await resolver.namespace_uuid(segments)
    if standing is not None and standing != root_uuid:
        raise NamespaceAlreadyExistsError(f"cannot undrop namespace {canonical!r}: another namespace holds the name now; drop it first")
    if len(segments) > 1:
        trash_doors.require_its_own_parent(record, standing=await resolver.namespace_uuid(segments[:-1]), name=canonical)
    return _DropToRestore(record=record, root_uuid=root_uuid)


def _restored_table_markers(table_records: list[TrashRecord], announcer: Announcer, *, author: str | None) -> dict[str, Announcement]:
    """The event an undrop files for each table it registers again, by the table's id."""
    restored_tables: dict[str, Announcement] = {}
    for t_rec in table_records:
        # A table that was only declared has no files and is not registered again.
        if not t_rec.location:
            continue
        t_segments = parse_identifier(t_rec.id)
        restored_tables[t_rec.id] = Announcement(
            evidence=NameResolves(segments=t_segments, uuid=t_rec.uuid),
            message=announcer.marker(
                t_segments,
                author=author,
                operation=REGISTER_TABLE,
                # From the record: the parent is still dropped, so its uuid cannot be read.
                uuids=DatasetUuids(table_uuid=t_rec.uuid, namespace_uuid=t_rec.namespace_uuid),
                source_uri=t_rec.location,
            ),
        )
    return restored_tables


class UndropLeftStandingError(request_lease.ChangeLanded, ConcurrentModificationError):
    """An undrop refused with part of the subtree restored and kept (409, code 14)."""


class _Undrop:
    """One undrop of a cascade's subtree: what it claims, what it has restored so far, and how it ends.

    Args:
        by: The undrop's own id, which its claim on each row carries.
        subtree: The trashed objects it restores.
    """

    def __init__(self, *, ns: LanceNamespace, settings: Settings, database: Database, by: str, subtree: list[TrashRecord]) -> None:
        self._ns = ns
        self._settings = settings
        self._database = database
        self._by = by
        self._subtree = subtree
        self._restored: list[str] = []
        self._registered: set[str] = set()
        #: The object being created or registered; if that fails, it may still have landed.
        self._recording: str | None = None
        #: Whether the restored subtree was checked against its parent, and what a failed undo left of it.
        self._asked = False
        self._left: set[str] = set()

    async def claim(self, *, name: str) -> None:
        """Claim every row of the subtree for this undrop, all or none.

        Raises:
            ConcurrentModificationError: Something of the subtree was restored, purged or claimed by another request
                since it was read; nothing changed.
            InvalidTableStateError: Something of it is past its grace period; nothing changed.
        """
        wanted = [each.uuid for each in self._subtree]
        try:
            async with self._database.writing() as session:
                claimed = {each.uuid for each in await trashing.claim_undrop(session, wanted, by=self._by)}
                if len(claimed) != len(wanted):
                    raise _SubtreeNotClaimedError(next(each for each in self._subtree if each.uuid not in claimed))
        except _SubtreeNotClaimedError as unclaimed:
            async with self._database.reading() as session:
                now = await trash.get(session, unclaimed.record.uuid)
            if now is not None and now.owed_step is None:
                trash_doors.require_restorable(now, name=now.id)
            raise ConcurrentModificationError(
                f"cannot undrop namespace {name}: {unclaimed.record.kind} {unclaimed.record.id} dropped with it changed while this request was being "
                "served, or another request is acting on it; retry shortly"
            ) from None

    async def rebuild_namespaces(self, namespace_records: list[TrashRecord], *, canonical: str) -> CreateNamespaceResponse:
        """Create the dropped namespaces again, in the order given, and return the answer for the one named `canonical`.

        Raises:
            NamespaceAlreadyExistsError: Another namespace took the first one's name; nothing was restored.
            UndropLeftStandingError: Another namespace took a later one's name.
        """
        response = CreateNamespaceResponse()
        for n_rec in namespace_records:
            # One already there under the record's uuid was restored by an earlier undrop, and counts as restored.
            n_segments = parse_identifier(n_rec.id)
            self._recording = n_rec.uuid
            created, kept = await create_or_keep_namespace(self._ns, n_segments, CreateNamespaceRequest(id=n_segments, properties=n_rec.properties))
            self._recording = None
            if kept and (created.properties or {}).get(UUID_PROPERTY) != n_rec.uuid:
                taken = f"cannot undrop namespace {n_rec.id}: another namespace took the name"
                raise UndropLeftStandingError(taken) if self._restored else NamespaceAlreadyExistsError(f"{taken}; drop it first")
            if n_rec.id == canonical:
                response = created
            self._restored.append(n_rec.uuid)
        return response

    async def require_admitted(self, resolver: Resolver, root: TrashRecord) -> None:
        """Put what was restored back in the trash if the parent was replaced or is being dropped, or if that cannot be read.

        Raises:
            ConcurrentModificationError: The parent changed, and all that was restored is back in the trash.
            LeftToTheCatalogError: The parent changed, and part of what was restored stands until the catalog settles it.
            ServiceUnavailableError: The store or the database did not answer.
        """
        self._asked = True
        try:
            await object_grants.require_undrop_admitted(self._ns, resolver, root)
        except Exception as unadmitted:
            undone = await self._detach_the_registered() and await self._drop_the_rebuilt()
            self._left = set(self._restored)
            if not isinstance(unadmitted, ConcurrentModificationError):
                raise
            if undone:
                raise ConcurrentModificationError(f"the undrop was refused and what it restored is back in the trash: {unadmitted}") from unadmitted
            standing = ", ".join(sorted(record.id for record in self._subtree if record.uuid in self._left))
            raise request_lease.LeftToTheCatalogError(
                f"the undrop was refused, and what it could not take back stands until the catalog settles its claim: {standing}: {unadmitted}"
            ) from unadmitted

    async def _detach_the_registered(self) -> bool:
        """Detach every table this undrop registered, and return whether all were. Never raises."""
        detached = True
        for record in [each for each in self._subtree if each.kind == "table" and each.uuid in self._restored]:
            if record.uuid in self._registered and not await self._detached(record):
                detached = False
                continue
            self._restored.remove(record.uuid)
        return detached

    async def _detached(self, record: TrashRecord) -> bool:
        """Detach one table, and return whether it is gone from its name. Never raises."""
        try:
            with suppress(TableNotFoundError):
                await run_in_threadpool(native.call, self._ns, "deregister_table", DeregisterTableRequest(id=parse_identifier(record.id)))
        except Exception as exc:  # noqa: BLE001 — the refusal is what the caller hears; a table left registered is restored
            log.error("undrop_refused_not_undone", extra={"table": record.id, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return False
        return True

    async def _drop_the_rebuilt(self) -> bool:
        """Drop every namespace this undrop created, deepest first, and return whether all were. Never raises.

        It stops at the first failure, so the namespaces above that one stay restored.
        """
        rebuilt = [each for each in self._subtree if each.kind == "namespace" and each.uuid in self._restored]
        for record in sorted(rebuilt, key=lambda each: -each.id.count(CATALOG_DELIMITER)):
            try:
                with suppress(NamespaceNotFoundError):
                    await run_in_threadpool(native.call, self._ns, "drop_namespace", DropNamespaceRequest(id=parse_identifier(record.id)))
            except Exception as exc:  # noqa: BLE001 — the refusal is what the caller hears; a namespace left standing is restored
                log.error("undrop_refused_not_undone", extra={"namespace": record.id, "error": f"{type(exc).__name__}: {exc}"[:300]})
                return False
            self._restored.remove(record.uuid)
        return True

    async def reregister_tables(self, table_records: list[TrashRecord], *, root: str) -> AsyncIterator[str]:
        """Register each table again at its old location, and yield its id once that is done.

        A table that was only declared has no files: it counts as restored and is not yielded.

        Raises:
            UndropLeftStandingError: Another table took the name of one of them, which stays in the trash.
        """
        so = self._settings.storage_options()
        for t_rec in table_records:
            if not t_rec.location:
                log.warning("undrop_skipped_declared_only_table", extra={"table": t_rec.id})
                self._restored.append(t_rec.uuid)
                continue
            t_segments = parse_identifier(t_rec.id)
            body = RegisterTableRequest(id=t_segments, location=table_objects.relative_location(t_rec.location, root=root))
            # Refused where another table has taken the location, so that two tables never share files.
            await registering.take_the_location_back(self._database, location=t_rec.location, canonical=t_rec.id, record_uuid=t_rec.uuid)
            self._recording = t_rec.uuid
            try:
                await run_in_threadpool(native.call, self._ns, "register_table", body)
            except TableAlreadyExistsError as taken:
                if (await run_in_threadpool(table_claims.resolve, self._ns, self._database, t_segments)).uuid != t_rec.uuid:
                    self._recording = None
                    raise UndropLeftStandingError(
                        f"cannot undrop table {t_rec.id}: another table took the name; what the undrop restored before it stands, and the rest is in the trash"
                    ) from taken
                log.info("undrop_table_already_registered", extra={"table": t_rec.id})
            self._recording = None
            self._registered.add(t_rec.uuid)
            self._restored.append(t_rec.uuid)
            await run_in_threadpool(warn_if_mixed_file_versions, t_rec.location, so, table=t_rec.id)
            yield t_rec.id

    async def end_part_way(self, resolver: Resolver, root: TrashRecord) -> None:
        """End a failed undrop: keep what it restored where `require_admitted` allows, and return the rest to the trash.

        Raises:
            ConcurrentModificationError: The parent changed, so nothing restored may stand.
            ServiceUnavailableError: The store or the database did not answer.
        """
        try:
            if self._restored and not self._asked:
                await self.require_admitted(resolver, root)
        finally:
            await self._give_back_the_rest()

    async def _give_back_the_rest(self) -> None:
        """Mark what was restored as live, and give up the claim on what is still in the trash. Never raises.

        The claims on what a failed undo left standing, and on the object in flight, stay for the catalog to settle.
        """
        restored = set(self._restored) - self._left
        rest = [each.uuid for each in self._subtree if each.uuid not in self._restored and each.uuid != self._recording]
        try:
            async with self._database.writing() as session:
                await trashing.confirm_undrop(session, restored, by=self._by)
                await trashing.withdraw_step(session, rest, step="undrop", by=self._by)
        except Exception as exc:  # noqa: BLE001 — the undrop's own failure is what its caller hears; the claims are settled by the catalog
            log.warning("undrop_claims_left", extra={"undrop": self._by, "error": f"{type(exc).__name__}: {exc}"[:300]})

    async def finish[T](self, *, owe: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """Mark the whole subtree as live, and record the undrop's event in the same transaction.

        Raises:
            InternalError: The claim on an object lapsed, and its grants were released before it was restored.
        """
        async with self._database.writing() as session:
            if left := await trashing.finish_undrop(session, [each.uuid for each in self._subtree], by=self._by):
                raise InternalError(f"the undrop restored {len(left)} object(s) after its claim lapsed and their grants were released; ask their owners")
            return await owe(session)


class _SubtreeNotClaimedError(Exception):
    """Rolls back an undrop's claim that could not take every row of its subtree."""

    def __init__(self, record: TrashRecord) -> None:
        super().__init__(record.id)
        self.record = record


@management_router.get("/{id}/protection", response_model_exclude_none=True)
async def get_namespace_protection(*, id: str, ns: NamespaceDep, database: DatabaseDep, resolver: ResolverDep) -> ProtectionResponse:
    """Return whether a namespace is protected from being dropped, and who protected it.

    Requires `can_get_metadata` on the namespace. Refused with 404 when it does not exist.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    namespace = await objects.identify_namespace(resolver, ns, segments)
    armer = await protections.armer(database, namespace.uuid)
    return ProtectionResponse(id=canonical, protected=armer is not None, set_by=armer)


@management_router.post("/{id}/protection", response_model_exclude_none=True)
async def set_namespace_protection(
    *,
    id: str,
    body: SetProtectionRequest,
    ns: NamespaceDep,
    database: DatabaseDep,
    token: CurrentToken,
    control: ControlEmitterDep,
    resolver: ResolverDep,
) -> ProtectionResponse:
    """Protect a namespace from being dropped, or stop protecting it.

    Requires `can_set_protection` on the namespace. A drop of a protected namespace, or of a namespace above it, is
    refused with 409 unless it is forced. Refused with 404 when the namespace does not exist or the caller cannot see it
    (403 where the caller sees nothing above it), and with 409 when it was replaced while the request ran. Protecting it
    is refused with 409 too while it is being dropped.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    namespace = await objects.identify_namespace(resolver, ns, segments)
    if body.protected:
        await hierarchy.hold_a_namespace_row(ns, namespace, database=database)
    else:
        await hierarchy.require_namespace_as_identified(ns, namespace)
    # Before the transaction opens, since this reads the store.
    event = await control.named(
        CatalogControlEvent(
            action="namespace_protected" if body.protected else "namespace_unprotected",
            object_type="namespace",
            object_id=namespace.fga_object(),
            object_name=canonical,
            actor=actor_of(token),
            extra={},
        )
    )
    await protections.change_announced(
        database, control, namespace.uuid, event=event, kind="namespace", change=ProtectionChange(protected=body.protected, by=record_actor_of(token))
    )
    return ProtectionResponse(id=canonical, protected=body.protected)


# The specification promises an empty body, and without `response_class` FastAPI sends `null`.
@spec_router.post("/{id}/exists", status_code=200, response_class=Response)
async def namespace_exists(*, id: str, ns: NamespaceDep, resolver: ResolverDep, body: NamespaceExistsRequest | None = None) -> Response:
    """Answer 200 with an empty body when a namespace exists, and 404 when it does not.

    Requires `can_get_metadata` on the namespace.
    """
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    await _standing_properties(ns, resolver, segments)
    return Response(status_code=200)


@spec_router.get("/{id}/table/list", response_model_exclude_none=True)
async def list_tables(
    *,
    id: str,
    ns: NamespaceDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    resolver: ResolverDep,
    tokens: ListingTokensDep,
    limit: ListLimit,
    page_token: str | None = None,
    include_declared: bool = True,
) -> ListTablesResponse:
    """List the tables directly inside a namespace.

    Requires `can_get_metadata` on the namespace. Only the tables the caller holds `can_get_metadata` on are answered, in
    name order. `include_declared=false` leaves out the tables that were declared and never written to. A page may be
    short, or empty, while more tables follow: read on while the answer has a `page_token`.
    """
    # A reader of one table holds `can_get_metadata` on the namespaces above it, so each table is checked by itself. Lance
    # is asked for every name, since a page cut before that check could skip tables the caller may see.
    segments = parse_identifier(id)
    listing = f"tables of {id}"
    after = tokens.read(listing, page_token, str)
    response, names = await namespace_subtrees.drain_tables(ns, segments)
    candidates = [(name, [*segments, name]) for name in names]
    response.tables, last = await visible_pages.authorized_names(
        decisions.authorization(context),
        fetch=visible_pages.in_hand(candidates),
        objects_of=partial(objects.listed_tables, resolver),
        after=after,
        limit=limit,
        kept=None if include_declared else partial(listings.holds_a_version, resolver, so),
    )
    response.page_token = tokens.seal(listing, last)
    return response
