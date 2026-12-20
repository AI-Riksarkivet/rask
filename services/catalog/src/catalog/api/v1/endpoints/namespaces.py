"""Namespace metadata endpoints."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from functools import partial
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
    RegisterTableRequest,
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
from catalog.api.pagination import ListLimit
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
from catalog.services import cascade_fences, namespace_subtrees, protections, request_lease, trash_doors, trashing, warehouses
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
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.naming import CATALOG_DELIMITER
from lakehouse.records import trash
from lakehouse.records.trash import TrashRecord


log = logging.getLogger(__name__)

spec_router = APIRouter(prefix="/v1/namespace", tags=["namespace"])

#: THE MANAGEMENT SURFACE ([[LH-021]]). rask-only governance mounts here, not on the spec prefix: a
#: spec client meeting `undrop` or `protection` on `/v1/table` has no way to tell a rask verb from a
#: Lance one. Deletion protection and the trash are the clearest case — the spec has `drop` and no
#: notion of a drop that can be taken back. It inherits the same three rungs as the
#: spec router (`api/v1/router.py`), so moving a route does not move it out of its gate.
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
    """Create a namespace via ``create_namespace``, owned by its creator and joined to its parent before it is recorded.

    Its ``namespace_created`` event is filed before the backend records it, with the evidence that ends a create the
    request stopped short of finishing (`NamespaceCreated`): a door that stopped after its write is completed by the
    catalog's relay, which names the namespace its parent's child and then sends the event, and a keyed resend is
    answered the create's success once that evidence holds."""
    # LANCE-ONLY (2026-08-15 ruling). A namespace carries no bytes, but its `properties` map is
    # where a client sets a DEFAULT format for the tables created under it — so accepting one here
    # would let the ruling be bypassed one level up from the door that enforces it.
    reject_unsupported_properties(body.properties if body else None)
    declared = write_judge.declares_requires_run(body.properties if body else None)
    # WHAT `mode` MEANS HERE, from spec.yaml's CreateNamespaceRequest: "Create: the operation fails
    # with 409. ExistOk: the operation succeeds and the existing namespace is kept. Overwrite: the
    # existing namespace is dropped and a new empty namespace with this name is created." The backend
    # honours none of them (it answers NamespaceAlreadyExists for every mode), so this door supplies all
    # three. A value that is none of the three is refused by the parse itself, as InvalidInput naming
    # it — the closed-vocabulary rule `modes.py` states for every mode this catalog reads.
    create_mode = CreateMode.parse(body.mode if body else None)
    segments = parse_identifier(id)
    # And it must not nest deeper than the authz model can resolve. Both read walkers have capped depth
    # for a while; nothing capped CREATION, so the estate could be driven into a shape where
    # Check(can_get_metadata, warehouse:X) errors instead of answering — taking browsing down for the
    # whole bucket, its owners included. Shape rung, so 400, and before the native call.
    hierarchy.require_namespace_depth(segments)
    # As the table doors (`catalog.api.idempotency`): a replay under the caller's key answers the first attempt and re-enters nothing.
    converge = await keyed.begin(target=fga_ids.canonical_object_id(segments), takeover=announcer.landed)
    if converge.replay is not None:
        return CreateNamespaceResponse.model_validate(converge.replay.body)
    req = body or CreateNamespaceRequest()
    req.id = reconcile_body_id(segments, req.id)
    # [[LH-519]] A uuid for the namespace this request creates (ADR 0173 §2, §6). An ExistOk that keeps one answers
    # the kept namespace's own, and an Overwrite's replacement is a new namespace with a new one.
    req.properties = with_minted_uuid(req.properties)
    minted = req.properties[UUID_PROPERTY]
    await _judge_run_rule_declaration(ns, context, resolver=resolver, segments=segments, declared=declared, mode=create_mode)
    create = _NamespaceCreate(ns=ns, context=context, database=database, resolver=resolver, segments=segments, minted=minted)
    created_event = await _namespace_created(context, resolver=resolver, segments=segments, minted=minted, req=req)
    await converge.intend([created_event.evidence], CreateNamespaceResponse(properties=req.properties))
    # FILED BEFORE THE GRANTS: the drift repair keeps the grants on a uuid no index records while a create's filing on it
    # stands, its door or the catalog's relay still settling it ([[LH-635]], `grant_reconcile.namespace_refusals`), so
    # the filing is what tells a create at work from a ghost, from the first grant it writes.
    async with announcer.announcing(door="create_namespace", target=fga_ids.namespace_object(minted), announcements=[created_event]) as filing:
        # The namespace's owner and its `parent` edge are written under the uuid minted above BEFORE the backend records it
        # ([[LH-585]], `object_grants.seed_namespace_before_write`), so a seed that fails has nothing to undo and no
        # namespace stands without them. They name the minted uuid, so they reach no namespace the request only finds
        # standing: an ExistOk that keeps one, or a create the backend refuses, takes them back.
        await object_grants.seed_namespace_before_write(context, resolver=resolver, segments=segments, uuid=minted)
        created = await _create_in_its_mode(create, req, create_mode)
        response = created.response
        if created.kept_existing:
            # NOT ON THE `ExistOk` KEEP PATH, for the grants and for the ANNOUNCEMENT alike: the namespace kept is another
            # caller's, under its own uuid and grants, and `namespace_created` would announce a creation that did not
            # happen to every subscriber of the control stream. The filing, never sent, goes with the block.
            await object_grants.take_back_seed(context, segments=segments, uuid=minted, reason="not_kept", resource="namespace")
            if declared and (response.properties or {}).get(write_judge.REQUIRES_RUN_PROPERTY) != write_judge.REQUIRED:
                # ExistOk keeps the namespace as it is, so a rule it does not already declare would not land. The rule is
                # declared once (ADR 0211): saying so beats a 200 that quietly ignored the declaration.
                raise NamespaceAlreadyExistsError(
                    f"namespace {id!r} already exists without {write_judge.REQUIRES_RUN_PROPERTY}; the rule is declared once, at create"
                )
            await converge.remember(200, response)
            return response
        await _require_parent_or_drop(create)
        await object_grants.name_namespace_child(context, resolver=resolver, segments=segments, uuid=minted)
        await filing.send(created_event)
    await converge.remember(200, response)
    return response


async def _namespace_created(context: AuthzContext, *, resolver: Resolver, segments: list[str], minted: str, req: CreateNamespaceRequest) -> Announcement:
    """The ``namespace_created`` event a create files before it writes. The create landed once its name resolves to the
    uuid it minted under the parent it was authorized on, which a namespace another request created, an ExistOk kept and
    an undone create never show."""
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
    """What the steps of one namespace create share: the namespace it names, the uuid it minted, and who asks."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # The connection, the database and the resolver are opaque collaborators, not values pydantic can judge.
    ns: SkipValidation[LanceNamespace]
    context: AuthzContext
    database: SkipValidation[Database]
    resolver: SkipValidation[Resolver]
    segments: list[str]
    #: The uuid this request minted for the namespace, which its grants are seeded under.
    minted: str


class _NamespaceCreated(BaseModel):
    """A namespace create's answer, and whether an ExistOk kept one already there."""

    model_config = ConfigDict(frozen=True)

    response: CreateNamespaceResponse
    kept_existing: bool


async def _create_in_its_mode(create: _NamespaceCreate, req: CreateNamespaceRequest, create_mode: CreateMode) -> _NamespaceCreated:
    """Create the namespace as ``create_mode`` says: the answer, and whether an ExistOk kept one already there."""
    # A create that fails takes back the grants seeded under ``minted`` unless the namespace stands.
    # RACE-FREE BY CATCHING RATHER THAN PRE-CHECKING. An `exists?` read followed by a create leaves a
    # window in which another caller creates the namespace; the backend's own refusal is the only
    # answer that cannot be stale.
    try:
        if create_mode is CreateMode.EXIST_OK:
            response, kept_existing = await create_or_keep_namespace(create.ns, create.segments, req)
        elif create_mode is CreateMode.OVERWRITE:
            response, kept_existing = (
                await _create_or_replace_empty_namespace(
                    create.ns,
                    context=create.context,
                    database=create.database,
                    resolver=create.resolver,
                    segments=create.segments,
                    req=req,
                ),
                False,
            )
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
    """Refuse a created namespace whose parent is not the one it was authorized under, or which a cascade above it is
    dropping, undoing the create first."""

    async def undo() -> None:
        await run_in_threadpool(native.call, create.ns, "drop_namespace", DropNamespaceRequest(id=create.segments))

    try:
        await object_grants.require_parent_as_authorized(
            create.ns, create.context.settings, create.context.client, resolver=create.resolver, resource="namespace", segments=create.segments
        )
        await object_grants.require_no_cascade_above(create.resolver, resource="namespace", segments=create.segments)
    except Exception:
        # A Restrict drop, which removes the namespace only while it holds nothing, so the undo destroys nobody's data.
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
    """The backend's create of a namespace that does not stand, sent with no mode, so a standing one raises
    ``NamespaceAlreadyExistsError``.

    The request's mode is the catalog's to apply (:func:`create_or_keep_namespace`, :func:`_create_or_replace_empty_namespace`).
    Measured on pylance 15.0.0, the `dir` backend honours it itself: an ``ExistOk`` create of a standing namespace
    answers as a create would, which the door could not tell from a namespace it made, so it would grant its caller
    roles on a namespace another principal owns; and ``Overwrite`` raises ``UnsupportedOperationError``.
    """
    return await run_in_threadpool(native.call, ns, "create_namespace", req.model_copy(update={"mode": None}))


async def create_or_keep_namespace(ns: LanceNamespace, segments: list[str], req: CreateNamespaceRequest) -> tuple[CreateNamespaceResponse, bool]:
    """Create the namespace, or KEEP the one already there. Returns ``(response, kept_existing)``.

    ``ExistOk`` SEMANTICS SUPPLIED HERE, OVER A BACKEND CREATE THAT REFUSES A STANDING NAMESPACE (:func:`create_afresh`):
    whether the namespace was kept is what decides whether its caller is granted anything, so only the backend's own
    refusal may say it, and two callers here want the semantics for different reasons.

    CATCHING RATHER THAN PRE-CHECKING. An ``exists?`` read followed by a create leaves a window another
    caller can create the namespace in, and the loser of that race would answer for a namespace it did not
    make. The backend's own refusal is the only answer that cannot be stale.

    The kept namespace is DESCRIBED rather than echoed, so a caller receives what the namespace
    actually is instead of a reflection of its own request.
    """
    try:
        return await create_afresh(ns, req), False
    except NamespaceAlreadyExistsError:
        described = await run_in_threadpool(native.call, ns, "describe_namespace", DescribeNamespaceRequest(id=segments))
        return CreateNamespaceResponse(properties=getattr(described, "properties", None)), True


async def _forget_namespace(context: AuthzContext, database: Database, *, namespace_uuid: str | None) -> None:
    """Remove what a dropped namespace leaves behind: the records kept under its uuid when the caller read one before
    the drop, and its FGA tuples, with those of every child an earlier attempt removed, which its `child` edges still
    name (``object_grants.end_removed_subtree``).

    Each step is idempotent — an absent record or tuple is already the post-condition — so a retry over a
    half-finished drop converges. A grant or record left behind governs nothing, since no other namespace holds the
    uuid it is keyed by ([[LH-524]]).
    """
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
    """Refuse a create that declares the run rule, or an Overwrite that would drop one, unless an admin asks (ADR 0211).

    The rule is declared once: no Lance operation alters a namespace's properties, so the catalog's own Overwrite is the
    only way to drop it, and it needs the same admin as the declaration. A namespace beneath one that declares it is
    bound by it whatever it declares itself (:func:`write_judge.requires_run`). An Overwrite reads the namespace's own
    declaration first, to know whether it drops one; a caller who may create beside it already reads it as a reader of
    the parent.

    Raises:
        PermissionDeniedError: The caller is not the namespace's project admin (or the estate admin).
    """
    replaced = await write_judge.declared_on(partial(resolver.namespace_properties, ns=ns), segments) if mode is CreateMode.OVERWRITE else False
    if not declared and not replaced:
        return
    project = await resolver.project_of(segments[0])
    await door_gates.require_run_rule_authority(context, project=project)


async def _create_or_replace_empty_namespace(
    ns: LanceNamespace,
    *,
    context: AuthzContext,
    database: Database,
    resolver: Resolver,
    segments: list[str],
    req: CreateNamespaceRequest,
) -> CreateNamespaceResponse:
    """``mode=Overwrite``: create the namespace, or drop the EMPTY one at the id and create it afresh.

    Spec (CreateNamespaceRequest.mode): "the existing namespace is dropped and a new empty namespace with
    this name is created". The drop is a RESTRICT drop, never a cascade: a create request is not where a
    caller decides to destroy a subtree, and the cascade's trash and descendant grants have no place on a
    create door. A namespace holding anything is refused 409 code 3 (NamespaceNotEmpty), naming what it
    holds, so the caller can empty it or drop it with ``behavior=Cascade`` deliberately.

    The drop clears the bar ``POST /v1/namespace/{id}/drop`` does: ``can_delete`` on the namespace (the
    router already checked create-on-parent) and its deletion protection. The old namespace's tuples,
    protection and policy go with it; the creator's grants name the replacement's own uuid.

    Catching rather than pre-checking, as in :func:`create_or_keep_namespace`: a create that wins needs no
    drop, and a concurrent create between the drop and the re-create answers the ordinary 409.
    """
    try:
        return await create_afresh(ns, req)
    except NamespaceAlreadyExistsError:
        pass
    canonical = fga_ids.canonical_object_id(segments)
    replaced = await objects.identify_namespace(resolver, ns, segments)
    await door_gates.require_relation(context, relation="can_delete", obj=replaced.fga_object(), label=fga_ids.addressed_object("namespace", canonical))
    await hierarchy.require_namespace_unprotected(database, replaced, force=False)
    _, tables = await namespace_subtrees.drain_tables(ns, segments)
    _, children = await namespace_subtrees.drain_namespaces(ns, segments)
    if tables or children:
        raise NamespaceNotEmptyError(
            f"cannot overwrite namespace '{canonical}': Overwrite drops only an empty namespace, and it holds "
            f"tables {tables} and namespaces {children}. Drop or move them first, or drop the namespace with behavior=Cascade."
        )
    await hierarchy.require_namespace_as_identified(ns, replaced)
    # A table landing between the listing and this drop is refused by the backend's own Restrict check.
    await run_in_threadpool(native.call, ns, "drop_namespace", DropNamespaceRequest(id=segments))
    await _forget_namespace(context, database, namespace_uuid=replaced.uuid)
    return await create_afresh(ns, req)


@spec_router.get("/{id}/list", response_model_exclude_none=True)
async def list_namespaces(
    *,
    id: str,
    ns: NamespaceDep,
    context: AuthzContextDep,
    resolver: ResolverDep,
    database: DatabaseDep,
    limit: ListLimit,
    page_token: str | None = None,
) -> ListNamespacesResponse:
    """List the child namespaces under ``id``; when FGA is on, filtered to what the caller can see.

    **THE SAME SPLIT ``list_tables`` BELOW APPLIES, and this route is why it is a split rather than a
    one-off.** ``authorize`` resolves this route's ``list`` action to ``can_get_metadata``, which C1
    redefined on a container as ``reader or can_get_metadata from child`` — correct for what it was
    for, since without it a grantee cannot resolve the breadcrumb to their own table. The consequence
    is that holding ``reader`` on ONE deep leaf opens this route on every ancestor, and the body
    answered with every sibling child-namespace name. Measured against the live store 2026-08-31: a
    holder of one leaf table checked ``can_get_metadata`` True on the parent and False on its sibling,
    and the sibling's NAME came back regardless.

    A namespace name is not a harmless header: a listing names data someone may not know exists, and a
    namespace name additionally leaks how a tenant organises data.

    So: the ROUTE still opens (narrowing it to 403 would restore the broken breadcrumb C1 fixed) and
    each ITEM is checked on the object itself, on ``can_get_metadata`` — the relation that governs
    seeing a namespace, as it governs seeing a table in the table listing ([[LH-570]]).

    Pagination is applied AFTER the filter for the reason ``list_tables`` records: a backend ``limit``
    truncates first, so a page could answer short and hand out a cursor that skips everything the
    filter removed.
    """
    segments = parse_identifier(id)
    if not segments:
        # THE ROOT'S CHILDREN ARE THE WAREHOUSES ([[LH-593]]): the estate's own and each that stands, read by name from the
        # token on. Each is judged like any other item, on `can_get_metadata`, so a caller is shown exactly the warehouses
        # they may see.
        # THE CANDIDATES ARE WHAT OPENFGA LISTS FOR THE CALLER where its answer is whole. A refused warehouse costs OpenFGA
        # a walk of its whole subtree (`visible_below from child`), so judging every warehouse grows with the estate:
        # measured 2026-12-20 on helm rev 281, 101 warehouses of 20 tables each, a caller seeing one waited p99 4.4 s under
        # load for 50 to 200 datastore queries a refusal. The list is reached from the caller's own grants. It only narrows
        # the candidates, each still judged and audited, so a wrong list can hide a warehouse and never show one; a list
        # that may be cut (`fga_reads.whole_object_list`) narrows nothing.
        estate = context.settings.estate_warehouse
        authz = decisions.authorization(context)
        among: set[str] | None = None
        if authz is not None:
            listed = await fga_reads.whole_object_list(
                authz.client,
                user=authz.subject,
                relation=visible_pages.LISTING_RELATION,
                object_type="warehouse",
                deadline_seconds=context.settings.fga_list_objects_deadline_seconds,
            )
            among = None if listed is None else {obj.removeprefix("warehouse:") for obj in listed}

        async def fetch(after: str | None, size: int) -> list[tuple[str, list[str]]]:
            async with database.reading() as session:
                return [(name, [name]) for name in await warehouses.served_ids_after(session, estate=estate, after=after, limit=size, among=among)]

        namespaces, token = await visible_pages.authorized_rows(authz, resolver, kind="namespace", fetch=fetch, page_token=page_token, limit=limit)
        return ListNamespacesResponse(namespaces=namespaces, page_token=token)
    response, names = await namespace_subtrees.drain_namespaces(ns, segments)
    response.namespaces, response.page_token = await visible_pages.authorized_page(
        decisions.authorization(context),
        resolver,
        kind="namespace",
        candidates=[(name, [*segments, name]) for name in names],
        page_token=page_token,
        limit=limit,
    )
    return response


@spec_router.post("/{id}/describe", response_model_exclude_none=True)
def describe_namespace(id: str, ns: NamespaceDep, body: DescribeNamespaceRequest | None = None) -> DescribeNamespaceResponse:
    """Return the metadata/properties of namespace ``id`` via ``describe_namespace``."""
    segments = reconcile_body_id(parse_identifier(id), body.id if body else None)
    req = DescribeNamespaceRequest(id=segments)
    return native.call(ns, "describe_namespace", req)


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
    """Drop namespace ``id`` (``drop_namespace``); revoke its FGA tuples — and, for a Cascade drop, every
    dropped child's — so a reused id can't inherit stale grants.

    Deletion protection (#73): a protection armed on the namespace's row refuses 409 unless ``force=true``.
    A CASCADE is checked against the whole SUBTREE before the native call — its children are destroyed
    inside that one call and never reach this door, so a protected table under a cascaded namespace
    would otherwise die silently. ``force`` turns the protection lock; over the namespace's own protection the FGA gate
    that ran first is the whole question, and over a protected descendant's it asks the warehouse owner's
    ``can_override_descendant_protection`` on the namespace ([[LH-633]]).

    With a grace period configured (#96), a CASCADE becomes RECOVERABLE: the subtree is detached —
    tables deregistered, namespaces emptied then dropped — with a trash record per destroyed object,
    and ``POST /management/v1/namespace/{id}/undrop`` rebuilds the whole subtree. ``purge=true`` is the same
    explicit opt-out the table door has, and asks the same ``can_skip_recovery_window``, here on the namespace. A plain
    RESTRICT drop stays destructive-but-cheap: the namespace it removes is empty by definition, and re-creating an empty
    namespace needs no trash."""
    segments = parse_identifier(id)
    if not segments:
        # Refused before anything is enumerated: a cascade of the root is every default-root table.
        raise InvalidInputError("the root namespace cannot be dropped")
    req = body or DropNamespaceRequest()
    # TWO ORTHOGONAL FIELDS, and this door read only one. `behavior` (below) decides what happens to
    # the CONTENTS; `mode` decides what happens when the namespace IS NOT THERE — "Fail (default):
    # the server must return 400 … Skip: the server must return 204 indicating the drop operation has
    # succeeded". Measured 2026-09-13 against a real `dir` backend: it raises NamespaceNotFound for
    # EVERY mode, `Skip` included, so the semantics have to be supplied here.
    #
    # `Skip` is the IDEMPOTENCY lever rather than a status-code nicety: it is how a client makes a
    # drop safe to retry, so a namespace a previous attempt already removed counts as success.
    #
    # BOTH ARE PARSED BEFORE THE PROTECTION READ, because both are closed sets and a value outside
    # either is refused as InvalidInput by the parse. That refusal is a shape answer: it costs no round
    # trip, and an outage of the control root must not answer 503 for a request malformed on its face.
    drop_mode = DropMode.parse(req.mode)
    # A Cascade drop (behavior=Cascade; case-insensitive per the lance spec) removes all child tables +
    # nested namespaces from storage. Their FGA grants must be revoked too, or a later object reusing a
    # child id would inherit the stale owner/reader/writer tuples (privilege bleed). Enumerate the
    # descendants BEFORE the drop (afterwards they can't be listed); only when FGA is on (else the revoke
    # loop is a no-op and the listing is wasted work). Restrict (the dir-backend default) errors on a
    # non-empty namespace, so there are never extra tuples to revoke on that path.
    cascade = DropBehavior.parse(req.behavior) is DropBehavior.CASCADE
    req.id = reconcile_body_id(segments, req.id)
    # As the table doors (`catalog.api.idempotency`): a replay under the caller's key answers the first attempt and re-enters
    # nothing. Its claim captures no namespace, so a second run cannot tell the namespace from one created under the name
    # since, which a cascade would remove: a resend taking over a lost drop is told its outcome is unknown.
    converge = await keyed.begin(target=fga_ids.canonical_object_id(segments), takeover="unknown")
    if converge.replay is not None:
        return DropNamespaceResponse.model_validate(converge.replay.body)
    target = _DropTarget(segments=segments, cascade=cascade, drop_mode=drop_mode, purge=purge, force=force, fence=uuid4().hex)
    try:
        return await _drop(ns, target, req, context=context, database=database, announcer=announcer, uuids=uuids, resolver=resolver, converge=converge)
    finally:
        if cascade:
            # Whatever the cascade came to: what it dropped no longer stands, and what it refused stands as it was. A
            # database that does not answer leaves the fence to its lease, and the door's own answer stands.
            with suppress(LanceNamespaceError):
                await cascade_fences.lower(database, by=target.fence)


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
    """The drop ``target`` asks for, from its identification to its answer, remembered under the caller's key."""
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
    plan = await _plan_the_drop(identified, uuids=uuids, settings=context.settings, database=database, announcer=announcer, token=context.token)
    async with announcer.announcing(
        door="drop_namespace", target=identified.dropped.fga_object(), announcements=[*plan.dropped_tables.values(), plan.dropped_namespace]
    ) as filing:
        if plan.recoverable:
            # A refusal before the mark withdraws what the cascade filed, so no relay tells a table it never detached
            # once another door detaches it; past the mark the cascade answers only refusals the catalog completes.
            async with filing.changing():
                removal = await _trash_the_cascade(ns, plan, settings=context.settings, database=database, filing=filing)
            await converge.remember(200, removal.response)
            return removal.response
        if target.cascade:
            # The dir backend cannot cascade (#117) — we enumerate and destroy bottom-up ourselves, announcing each table as
            # it goes ([[LH-495]]): the retry after a failure part-way lists only what still stands.
            removal = await _destroy_announcing_each_table(ns, plan, settings=context.settings, database=database, filing=filing, fence=target.fence)
        else:
            restricted = await _drop_restrict(ns, req, drop_mode=target.drop_mode, converge=converge)
            if restricted.skipped:
                return restricted.response
            # A Restrict drop removes no table itself.
            removal = _CascadeRemoval(response=restricted.response, removed_tables=frozenset())
        removed = [item for item in identified.descendants if item.kind == "namespace" or tuple(item.segments) in removal.removed_tables]
        await _end_what_a_destroying_drop_removed(plan, removed, context=context, database=database)
        # Sent with the count of what this drop removed, under the id the planned event was filed with.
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
    #: The id the cascade's fence names its request by.
    fence: str


class _IdentifiedDrop(BaseModel):
    """A drop's namespace and the subtree a cascade removes, as the door identified them."""

    model_config = ConfigDict(frozen=True)

    target: _DropTarget
    dropped: objects.GovernedObject
    descendants: list[objects.GovernedObject]
    #: The tables listed under it that no uuid identifies: a cascade detaches each, with nothing of its own to end or keep.
    unidentified: list[UnidentifiedTable]


class _DropPlan(BaseModel):
    """What an identified drop announces, and whether the trash keeps what it removes."""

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
    """The namespace and subtree ``target`` drops, judged unprotected; a ``Skip`` of a namespace not there is answered.

    A cascade's ``purge=true`` under a recovery window, and its ``force=true`` over a protected descendant, each ask the
    warehouse owner's verb on the namespace (:data:`SKIP_RECOVERY_WINDOW_RELATION`,
    :data:`OVERRIDE_DESCENDANT_PROTECTION_RELATION`), here, before anything changes. ``force`` over the namespace's own
    protection asks nothing more than the drop's rung.
    """
    # The namespace the request was authorized on, with the uuid its records are kept under (ADR 0173 §8). A `Skip` of a
    # namespace that is not there answers here, before anything is enumerated.
    try:
        dropped = await objects.identify_namespace(resolver, ns, target.segments)
    except NamespaceNotFoundError:
        if target.drop_mode is not DropMode.SKIP:
            raise
        return await _skipped(converge)
    await hierarchy.require_namespace_unprotected(database, dropped, force=target.force)
    listed = Descendants(identified=[], unidentified=[])
    # Enumerated whenever a CASCADE is asked for — not only when FGA is on, as it used to be. A cascade
    # destroys children INSIDE the single native call, so they never re-enter this door: without this
    # list, a protected table under a cascade-dropped namespace died silently while the docstring
    # claimed protection covered it. The tuple-revoke below consumes the same list when FGA is on.
    if target.cascade:
        # FENCED BEFORE IT LISTS (`catalog.services.cascade_fences`): a create recorded after the listing finds the fence
        # and is undone and refused, so the cascade leaves nothing standing in the namespace it drops.
        await cascade_fences.raise_fence(database, dropped.uuid, segments=target.segments, by=target.fence)
        # A CASCADE TOUCHES EXISTENCE EARLIER than the drop itself — it enumerates the subtree first —
        # so a `Skip` guarding only the drop below would still raise for the caller most likely to be
        # retrying. Narrow on purpose: this covers the NAMED namespace being absent, never a descendant
        # vanishing mid-destroy, which is a real error and must not read as a skip.
        try:
            listed = await objects.identify_descendants(ns, database, await run_in_threadpool(namespace_subtrees.collect_descendants, ns, target.segments))
        except NamespaceNotFoundError:
            if target.drop_mode is not DropMode.SKIP:
                raise
            return await _skipped(converge)
        # Protection is a property of the SUBTREE, so it is checked against every id about to die, and
        # the refusal NAMES the protected descendant — "something in here is protected" is not an
        # answer anyone can act on. `force` turns this lock, and since a descendant's protection is its own owner's, the
        # caller turning it holds the warehouse owner's verb for it.
        await hierarchy.require_descendants_unprotected(database, listed.identified, force=target.force)
        canonical = fga_ids.canonical_object_id(target.segments)
        if target.force and await hierarchy.protected_descendants(database, listed.identified):
            await door_gates.require_relation(context, relation=OVERRIDE_DESCENDANT_PROTECTION_RELATION, obj=dropped.fga_object(), label=canonical)
        if target.purge and await trash_doors.drop_grace_days(database, context.settings, target.segments) > 0:
            await door_gates.require_relation(context, relation=SKIP_RECOVERY_WINDOW_RELATION, obj=dropped.fga_object(), label=canonical)
    # The backend drops by name, so the name is asked once more, as late as the drop allows, to hold that namespace.
    await hierarchy.require_namespace_as_identified(ns, dropped)
    return _IdentifiedDrop(target=target, dropped=dropped, descendants=listed.identified, unidentified=listed.unidentified)


async def _skipped(converge: idem.Converge) -> DropNamespaceResponse:
    """What a ``Skip`` drop of a namespace that is not there answers, remembered under the caller's key."""
    answer = DropNamespaceResponse()
    await converge.remember(200, answer)
    return answer


async def _plan_the_drop(
    drop: _IdentifiedDrop, *, uuids: ObjectUuids, settings: Settings, database: Database, announcer: Announcer, token: Caller | None
) -> _DropPlan:
    """The grace an identified drop is kept under and the announcements it files before removing anything."""
    # What every announcement below names the objects by, read while they still stand (ADR 0173 §10).
    own = await uuids.namespace(drop.target.segments)
    known = {tuple(item.segments): await uuids.table(item.segments, uuid=item.uuid) for item in drop.descendants if item.kind == "table"}
    # #96: with a grace period, a cascade DETACHES the subtree (trash record per child) instead of
    # destroying it inside the one native call — see `namespace_subtrees.trash_subtree` for why the native cascade and a
    # trash record cannot coexist. `purge=true` is the explicit destroy-now, as at the table door.
    grace = 0.0 if drop.target.purge or not drop.target.cascade else await trash_doors.drop_grace_days(database, settings, drop.target.segments)
    recoverable = grace > 0
    # The tables this cascade removes itself. A listed table that left before its turn ([[LH-586]]: a drop of its own,
    # or a rename that carried it out alive) is not among them, so no step below announces, tracks or ends it.
    # What the drop announces is filed before it removes anything, so a drop that fails after removing something still
    # announces it ([[LH-576]]): a drop marker per table it means to remove, each landed once that table is registered
    # under no name and no recoverable drop keeps it (`Unregistered`), and its own `namespace_dropped`, landed once the
    # namespace's name names it no longer. Its limits: the store cannot tell which actor retired a table, so another's
    # deregister or destroying drop after this door died satisfies it too, and this door's event goes out as well, under
    # its own ids. A recoverable cascade's marker is landed once its table's row is marked dropped by this cascade
    # (`TrashedUnder`): the mark is the drop, which the catalog completes where the door stops (ADR 0230 §1).
    cascade = namespace_subtrees.Cascade(
        segments=drop.target.segments,
        root_uuid=drop.dropped.uuid,
        parent_uuid=own.namespace_uuid,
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
    # A table no uuid identifies is announced as the estate admin's deregister announces one, by name on the control lane,
    # whether the cascade is recoverable or not: no trash keeps it.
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
    """What a cascade answered, and the tables it removed itself."""

    model_config = ConfigDict(frozen=True)

    response: DropNamespaceResponse
    removed_tables: frozenset[tuple[str, ...]]


async def _trash_the_cascade(ns: LanceNamespace, plan: _DropPlan, *, settings: Settings, database: Database, filing: Filing) -> _CascadeRemoval:
    """Detach a recoverable cascade's subtree into the trash and announce it: the answer, and the tables it removed.

    The cascade's `namespace_dropped` is owed in the transaction that marks the subtree dropped (ADR 0230 §7) and sent
    once the subtree is detached, after a `drop_table` marker per table, as the table door sends one: a follower of the
    feed learns a table is gone only from these ([[LH-144]]), and the undrop sends a `register_table` marker per table.
    A protection the mark overrode stays armed, so an undrop restores the subtree as protected as it was. A table no uuid
    identifies is detached, kept by no trash, and announced by its `table_deregistered`.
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
    # Long running, as the spec reads a `transaction_id`: the subtree's bytes are deleted later, by the purge, and
    # each table's deletion is tracked through DescribeTransaction as `<table id>$<its uuid>`, as at the table door.
    response = DropNamespaceResponse(transaction_id=[fga_ids.canonical_object_id([*item.segments, item.uuid]) for item in detached] or None)
    return _CascadeRemoval(response=response, removed_tables=frozenset(tuple(item.segments) for item in detached))


async def _destroy_announcing_each_table(  # noqa: PLR0913 — the cascade's collaborators
    ns: LanceNamespace, plan: _DropPlan, *, settings: Settings, database: Database, filing: Filing, fence: str
) -> _CascadeRemoval:
    """Destroy a cascade's subtree bottom-up, sending each table's drop marker as it goes: the answer, and the tables removed.

    The fence on the namespace is renewed as each table goes (:func:`cascade_fences.renew`), so it holds for as long as
    the cascade works, however many tables it removes: nothing marks a destroying cascade's namespace dropped before
    its own drop, so without it a create past the fence's lease would stand on in a namespace the cascade then drops."""
    removed_tables: set[tuple[str, ...]] = set()
    async for table in namespace_subtrees.destroy_subtree(
        ns, settings, database, cascade=plan.cascade, descendants=plan.drop.descendants, unidentified=plan.drop.unidentified
    ):
        removed_tables.add(tuple(table))
        await filing.send(plan.dropped_tables[tuple(table)])
        await cascade_fences.renew(database, by=fence, segments=plan.cascade.segments)
    return _CascadeRemoval(response=DropNamespaceResponse(), removed_tables=frozenset(removed_tables))


class _RestrictDrop(BaseModel):
    """What a Restrict drop answered, and whether that answer is a ``Skip`` of a namespace not there."""

    model_config = ConfigDict(frozen=True)

    response: DropNamespaceResponse
    skipped: bool


async def _drop_restrict(ns: LanceNamespace, req: DropNamespaceRequest, *, drop_mode: DropMode, converge: idem.Converge) -> _RestrictDrop:
    """A Restrict drop of the namespace ``req`` names, and whether it answered a ``Skip`` of one that is not there."""
    try:
        response = await run_in_threadpool(native.call, ns, "drop_namespace", req)
    except NamespaceNotFoundError:
        if drop_mode is not DropMode.SKIP:
            raise
        return _RestrictDrop(response=await _skipped(converge), skipped=True)
    return _RestrictDrop(response=response, skipped=False)


async def _end_what_a_destroying_drop_removed(plan: _DropPlan, removed: list[objects.GovernedObject], *, context: AuthzContext, database: Database) -> None:
    """End what each object a destroying drop removed holds, the descendants first, then the namespace's own."""
    # End what each removed object holds AFTER the drop commits, so a failed or Restrict-refused drop leaves all of it in
    # place: the descendants first, found by the catalog's listing and by the `child` edges a failed earlier attempt
    # left, each one's protection and maintenance policy before its grants, then the namespace's own. NOT on a
    # recoverable cascade (#96, the #75 rule): undrop rebuilds the subtree, and each object must come back configured
    # as it was and reachable by the owner, the one person who needs to undrop it. Those die with the bytes — at
    # purge, or when the sweep's expiry reclaims the trash.
    async for _ in object_grants.end_removed_subtree(context, database=database, root_uuid=plan.drop.dropped.uuid, removed=removed):
        pass


@management_router.get("/{id}/tasks", response_model_exclude_none=True)
async def namespace_tasks(
    id: str,
    resolver: ResolverDep,
    uuid: TrashedUuidQuery = None,
) -> list[TrashEntry]:
    """What is queued for THIS namespace — a pending trash expiry after a recoverable cascade (#96).
    Same contract as the table door: an undrop deadline the owner cannot see is not a safety
    feature. Reader-gated by the router (``tasks`` is a metadata read). One entry per dropped
    namespace that held the name and that the caller may see, each with its uuid ([[LH-525]])."""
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
    token: CurrentToken,
    announcer: AnnouncerDep,
    resolver: ResolverDep,
    uuid: TrashedUuidQuery = None,
) -> CreateNamespaceResponse:
    """Recover a cascade-dropped SUBTREE from the trash (#96) — the plural undrop.

    The unit of a cascade is the subtree, so the unit of its recovery is too. The door claims every row the cascade
    marked under (and including) ``id`` in one statement, each where it is still restorable, so an undrop and the
    trash's release of the same subtree have one winner (ADR 0230 §1). It then re-creates each namespace
    shallowest-first and re-registers each table at its old id from its still-present bytes, and returns the rows to live
    objects', in the transaction that owes its event. Owner-gated like the table door (``undrop`` maps
    to the delete rung).

    Not atomic: an undrop that fails part-way finishes what it restored and gives the rest back to the trash, where
    each branch and table is restored by an undrop of its own; one that stops is settled so by the catalog
    (`catalog.api.owed_steps`). Namespace creates keep a namespace already there and an already-registered table is
    treated as recovered. 404 when no drop keeps the namespace: an expired or never-trashed drop is unrecoverable, and
    saying so beats a 200 that recovers nothing. A declared-only table (no recorded location) is skipped with a
    warning: there were no bytes to lose.

    THE UNDROP RESTORES ONE CASCADE ([[LH-525]], ADR 0173 §9). A name is free once its namespace is dropped, so the door
    restores the namespace its caller names (``?uuid=`` when several held the name, 409 listing each one's uuid and
    deadline otherwise) and what the cascade that dropped it filed under it, each object under its own uuid. While
    another namespace holds the name, or the parent's name is held by a namespace other than the one it was dropped
    from, it answers 409, and so it does (code 14) under a namespace a cascade is dropping, what it restored detached
    and dropped again."""
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    # As the table doors (`catalog.api.idempotency`): a replay under the caller's key answers the first attempt and re-enters nothing.
    converge = await keyed.begin(target=canonical, takeover=announcer.landed)
    if converge.replay is not None:
        return CreateNamespaceResponse.model_validate(converge.replay.body)
    restoring = await _the_drop_to_restore(resolver, segments=segments, canonical=canonical)
    record, root_uuid = restoring.record, restoring.root_uuid
    subtree = await _dropped_with(database, record, canonical=canonical)
    # Shallowest first — a parent manifest row must exist before its children's create/register.
    namespace_records = sorted((r for r in subtree if r.kind == "namespace"), key=lambda r: r.id.count(CATALOG_DELIMITER))
    table_records = [r for r in subtree if r.kind == "table"]
    # Before anything is rebuilt: a residue record's table was destroyed, not trashed ([[LH-532]]).
    for t_rec in table_records:
        trash_doors.require_restorable(t_rec, name=t_rec.id)
    # What the undrop announces is filed before it rebuilds anything, as the table undrop files its own ([[LH-576]]): a
    # marker per table it re-registers, landed once the table's name names it again, and its own `namespace_undropped`,
    # landed once the namespace's name does. A restored table lineage never hears of is skipped by its feed for good
    # ([[LH-144]]), so an undrop that stops midway leaves each one to the relay of events owed.
    restored_tables = _restored_table_markers(table_records, announcer, author=token.subject if token is not None else None)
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
                actor=actor_of(token),
                extra={"namespaces": len(namespace_records), "tables": len(table_records) - declared_only, "declared_only_skipped": declared_only},
            )
        ),
    )
    # The undrop landed once the namespace's name names the namespace it restores, as its own event is judged.
    await converge.intend([restored_namespace.evidence], CreateNamespaceResponse(properties=record.properties))
    async with announcer.announcing(
        door="undrop_namespace", target=fga_ids.namespace_object(root_uuid), announcements=[*restored_tables.values(), restored_namespace]
    ) as filing:
        undrop = _Undrop(ns=ns, settings=settings, database=database, by=uuid4().hex, subtree=subtree)
        await undrop.claim(name=canonical)
        try:
            response = await undrop.rebuild_namespaces(namespace_records, canonical=canonical)
            registered = [restored async for restored in undrop.reregister_tables(table_records, root=root)]
            # Asked once the whole subtree is recorded, as every fenced door asks once its object is: a cascade above
            # whose fence this reading misses lists all of it. Its tables are told only past it.
            await undrop.require_no_cascade_above(resolver, segments=segments)
            for restored in registered:
                await filing.send(restored_tables[restored])
        except Exception:
            await undrop.give_back_the_rest()
            raise
        # NO SEED: an undrop is a pure restore (owner ruling, diff2 F10 item 4b), on this door for the same reason as
        # the table door. The recoverable cascade kept every tuple, so the descendants' owners are intact, and a seed
        # would only add whoever pressed the button on the root of a subtree they may have had no claim to.
        owed = await undrop.finish(owe=partial(filing.owe, announcement=restored_namespace))
        await filing.sent(owed)
    await converge.remember(200, response)
    return response


async def _dropped_with(database: Database, record: TrashRecord, *, canonical: str) -> list[TrashRecord]:
    """The rows the cascade that dropped the namespace ``record`` names marked, at its name and under it: undropping a
    namespace that cascade dropped below its own root restores that branch of it, once its parent stands again."""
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
    """The trash record an undrop of ``segments`` restores and the uuid it keeps, once nothing refuses restoring it."""
    trashed = await resolver.admitted_trash("namespace", segments)
    if not trashed:
        raise NamespaceNotFoundError(f"no recoverable drop for namespace: {canonical}. The grace period may have expired, or the drop purged its subtree.")
    record = trash_doors.the_one_to_restore(trashed, kind="namespace", name=canonical)
    trash_doors.require_restorable(record, name=canonical)
    root_uuid = record.uuid
    standing = await resolver.namespace_uuid(segments)
    if standing is not None and standing != root_uuid:
        raise NamespaceAlreadyExistsError(f"cannot undrop namespace {canonical!r}: another namespace holds the name now; drop it first")
    if len(segments) > 1:
        trash_doors.require_its_own_parent(record, standing=await resolver.namespace_uuid(segments[:-1]), name=canonical)
    return _DropToRestore(record=record, root_uuid=root_uuid)


def _restored_table_markers(table_records: list[TrashRecord], announcer: Announcer, *, author: str | None) -> dict[str, Announcement]:
    """The ``register_table`` marker an undrop files for each table it re-registers, by the table's id."""
    restored_tables: dict[str, Announcement] = {}
    for t_rec in table_records:
        # A declared-only table kept no bytes, so it is not re-registered and gets no marker.
        if not t_rec.location:
            continue
        t_segments = parse_identifier(t_rec.id)
        restored_tables[t_rec.id] = Announcement(
            evidence=NameResolves(segments=t_segments, uuid=t_rec.uuid),
            message=announcer.marker(
                t_segments,
                author=author,
                operation=REGISTER_TABLE,
                # The record's own, stamped by the cascade: the parent is still dropped here, so no describe names it.
                uuids=DatasetUuids(table_uuid=t_rec.uuid, namespace_uuid=t_rec.namespace_uuid),
                source_uri=t_rec.location,
            ),
        )
    return restored_tables


class UndropLeftStandingError(request_lease.ChangeLanded, ConcurrentModificationError):
    """A namespace's undrop refused under a cascade's fence whose undo left part of the subtree restored (409, code 14):
    what stands is confirmed live, so a resend under the caller's key is answered from what the first attempt left
    rather than run afresh against a subtree no longer in the trash."""


class _Undrop:
    """One undrop of a cascade's subtree: the rows it claims, what it has restored so far, and how it ends.

    Args:
        ns: The connection the subtree is rebuilt through.
        settings: The catalog's settings.
        database: The catalog's database.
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
        #: The tables it registered, which a refusal past their registration detaches again.
        self._registered: set[str] = set()
        #: The table whose registration is in flight: a registration that fails may have landed.
        self._registering: str | None = None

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
        """Re-create the cascade's namespaces shallowest first; the response of the namespace ``canonical`` names."""
        response = CreateNamespaceResponse()
        for n_rec in namespace_records:
            # THROUGH THE SHARED SEAM, which keeps a namespace already there: a namespace the catalog, or an earlier
            # undrop of this branch's parent, already rebuilt is restored, not refused.
            n_segments = parse_identifier(n_rec.id)
            created, _kept = await create_or_keep_namespace(self._ns, n_segments, CreateNamespaceRequest(id=n_segments, properties=n_rec.properties))
            if n_rec.id == canonical:
                response = created
            self._restored.append(n_rec.uuid)
        return response

    async def require_no_cascade_above(self, resolver: Resolver, *, segments: list[str]) -> None:
        """Refuse an undrop whose subtree was recorded under a namespace a cascade is dropping, asked once every table of
        it is registered, as a create is refused there (:func:`object_grants.require_no_cascade_above`): each table it
        registered detached again, then each namespace it rebuilt dropped again deepest first, so each stays in the
        trash as it was once its claim is given up. Where a detach or a drop fails, what stands stays restored, and the
        cascade's own drop of the namespace above is refused while it stands.

        Raises:
            ConcurrentModificationError: A namespace above ``segments`` is being dropped, and all the undrop restored is
                back in the trash.
            UndropLeftStandingError: A namespace above ``segments`` is being dropped, and part of what the undrop restored
                stands.
        """
        try:
            await object_grants.require_no_cascade_above(resolver, resource="namespace", segments=segments)
        except ConcurrentModificationError as exc:
            above = f"a namespace above namespace {fga_ids.canonical_object_id(segments)} is being dropped by a cascade"
            if await self._detach_the_registered() and await self._drop_the_rebuilt():
                raise ConcurrentModificationError(f"{above}; the undrop was refused and what it restored is back in the trash") from exc
            standing = ", ".join(sorted(record.id for record in self._subtree if record.uuid in self._restored))
            raise UndropLeftStandingError(f"{above}; the undrop was refused, and what it could not take back stands restored: {standing}") from exc

    async def _detach_the_registered(self) -> bool:
        """Detach each table this undrop registered, and count it and each declared-only table restored no longer;
        whether every detach landed. Never raises."""
        detached = True
        for record in [each for each in self._subtree if each.kind == "table" and each.uuid in self._restored]:
            if record.uuid in self._registered and not await self._detached(record):
                detached = False
                continue
            self._restored.remove(record.uuid)
        return detached

    async def _detached(self, record: TrashRecord) -> bool:
        """Detach the table ``record`` names; whether its name no longer leads to it. Never raises."""
        try:
            with suppress(TableNotFoundError):
                await run_in_threadpool(native.call, self._ns, "deregister_table", DeregisterTableRequest(id=parse_identifier(record.id)))
        except Exception as exc:  # noqa: BLE001 — the refusal is what the caller hears; a table left registered is restored
            log.error("undrop_refused_not_undone", extra={"table": record.id, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return False
        return True

    async def _drop_the_rebuilt(self) -> bool:
        """Drop each namespace this undrop rebuilt, deepest first, and count it restored no longer; stop at the first
        drop that fails, the namespaces above it staying restored. Whether every drop landed. Never raises."""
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
        """Re-register each of the cascade's tables from its bytes and yield its id once it is registered, for the door
        to announce. A table only declared held no bytes and is restored unannounced."""
        so = self._settings.storage_options()
        for t_rec in table_records:
            if not t_rec.location:
                log.warning("undrop_skipped_declared_only_table", extra={"table": t_rec.id})
                self._restored.append(t_rec.uuid)
                continue
            # The RELATIVE key register_table accepts, the one the row's URL decodes to under the root, as at the table
            # undrop ([[LH-517]]).
            t_segments = parse_identifier(t_rec.id)
            body = RegisterTableRequest(id=t_segments, location=table_objects.relative_location(t_rec.location, root=root))
            # The cascade kept each table's row; another row at the location means another table now resolves to these
            # bytes, as at the table door ([[LH-204]]).
            await registering.take_the_location_back(self._database, location=t_rec.location, canonical=t_rec.id, record_uuid=t_rec.uuid)
            self._registering = t_rec.uuid
            try:
                await run_in_threadpool(native.call, self._ns, "register_table", body)
            except TableAlreadyExistsError:
                log.info("undrop_table_already_registered", extra={"table": t_rec.id})
            self._registering = None
            self._registered.add(t_rec.uuid)
            self._restored.append(t_rec.uuid)
            await run_in_threadpool(warn_if_mixed_file_versions, t_rec.location, so, table=t_rec.id)
            yield t_rec.id

    async def give_back_the_rest(self) -> None:
        """End an undrop that failed part-way: the rows of what it restored go, and its claim on the rest is withdrawn,
        each object staying in the trash as it was. The claim on a table whose registration was in flight stays, for the
        catalog to settle by what the name resolves to. Never raises: a claim left standing is the catalog's to settle."""
        restored = set(self._restored)
        rest = [each.uuid for each in self._subtree if each.uuid not in restored and each.uuid != self._registering]
        try:
            async with self._database.writing() as session:
                await trashing.confirm_undrop(session, self._restored, by=self._by)
                await trashing.withdraw_step(session, rest, step="undrop", by=self._by)
        except Exception as exc:  # noqa: BLE001 — the undrop's own failure is what its caller hears; the claims are settled by the catalog
            log.warning("undrop_claims_left", extra={"undrop": self._by, "error": f"{type(exc).__name__}: {exc}"[:300]})

    async def finish[T](self, *, owe: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """Delete every row of the subtree, its objects being live again, and owe the undrop's event in that transaction.

        Raises:
            InternalError: A row's claim lapsed and a release took its object's grants before it was restored.
        """
        async with self._database.writing() as session:
            # A claim the catalog withdrew as lapsed left its row in the trash beside a live object: it goes all the
            # same, unless a release took its grants meanwhile.
            if left := await trashing.finish_undrop(session, [each.uuid for each in self._subtree], by=self._by):
                raise InternalError(f"the undrop restored {len(left)} object(s) after its claim lapsed and their grants were released; ask their owners")
            return await owe(session)


class _SubtreeNotClaimedError(Exception):
    """An undrop's claim left a row of its subtree unclaimed, so the claim is rolled back."""

    def __init__(self, record: TrashRecord) -> None:
        super().__init__(record.id)
        self.record = record


@management_router.get("/{id}/protection", response_model_exclude_none=True)
async def get_namespace_protection(*, id: str, ns: NamespaceDep, database: DatabaseDep, resolver: ResolverDep) -> ProtectionResponse:
    """Read the namespace's deletion-protection flag (#123) — the table door's read, one rung up."""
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
    """Set or clear deletion protection on namespace ``id`` (#73). Owner-gated by the router
    (``protection`` maps to ``can_set_protection``, held by the namespace's owner, so a writer cannot arm or disarm the
    safety on what it writes). The table door's contract: a column of the namespace's own row, armed or cleared in one
    transaction with its announcement."""
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    namespace = await objects.identify_namespace(resolver, ns, segments)
    await hierarchy.require_namespace_as_identified(ns, namespace)
    # Named before the transaction opens, since naming reads the store (ADR 0230 §7).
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


#: The spec gives `exists` a 200 with NO `content:` block — *"Success, no content"* — so a conforming
#: server sends an empty body. A handler annotated `-> None` sends `application/json` with the four
#: bytes `null`, which a strict client reads as a JSON document where the contract promised none.
#: `response_class=Response` is what makes FastAPI emit nothing; `status_code=200` alone does not.
@spec_router.post("/{id}/exists", status_code=200, response_class=Response)
def namespace_exists(id: str, ns: NamespaceDep, body: NamespaceExistsRequest | None = None) -> Response:
    """Check that namespace ``id`` exists via ``namespace_exists`` — 200 on success (spec 0.9), else error."""
    req = NamespaceExistsRequest(id=reconcile_body_id(parse_identifier(id), body.id if body else None))
    native.call(ns, "namespace_exists", req)
    return Response(status_code=200)


@spec_router.get("/{id}/table/list", response_model_exclude_none=True)
async def list_tables(
    *,
    id: str,
    ns: NamespaceDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    resolver: ResolverDep,
    limit: ListLimit,
    page_token: str | None = None,
    include_declared: bool = True,
) -> ListTablesResponse:
    """List the tables under namespace ``id``; when FGA is on, filtered to what the caller may see
    (``can_get_metadata``). ``include_declared=false`` lists only the tables that hold a committed version, each judged by
    its own storage (:func:`catalog.api.listings.holding_a_version`, [[LH-528]]).

    **WHY THIS FILTERS AT ALL — the route's gate stopped implying its contents.** The router mounts
    every endpoint here under ``authorize``, which resolves this route's ``list`` action to
    ``can_get_metadata``; C1 (upward visibility) then redefined that on a namespace as
    ``reader or can_get_metadata from child``. The widening is correct for what it was for — without
    it a grantee could not resolve the breadcrumb to their own table and every list above it 403'd —
    but it means holding ``reader`` on ONE table opens this route, and the route used to answer with
    every SIBLING table's name. Measured against both compiled models: before ``14a84022`` the check
    was ``false`` (403); after it, ``true`` (200, full listing). A table list is not a harmless header:
    it names data someone may not know exists.

    So the route and the item are checked apart: the ROUTE may open on
    ``can_get_metadata``, each ITEM is checked on the object itself. ``list_all_tables`` (``tables.py``)
    has always done this; that this route did not was the inconsistency, not the policy.

    **Pagination moved off the native call, for the reason it moved there too (#141).** A backend
    ``limit`` truncates BEFORE the filter, so ``limit=10`` could answer 2 and hand out a cursor that
    skips everything the filter removed — pages that silently drop tables the caller CAN read. The
    native call is therefore unpaginated and the keyset cursor is applied to the filtered list. The
    list is sorted and deduped first because the cursor is the last NAME of the previous page and is
    stable only over an ordered one.
    """
    segments = parse_identifier(id)
    response, names = await namespace_subtrees.drain_tables(ns, segments)
    candidates = [(name, [*segments, name]) for name in names]
    if not include_declared:
        candidates = await listings.holding_a_version(resolver, so, candidates)
    response.tables, response.page_token = await visible_pages.authorized_page(
        decisions.authorization(context), resolver, kind="table", candidates=candidates, page_token=page_token, limit=limit
    )
    return response
