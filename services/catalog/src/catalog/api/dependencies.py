"""Shared FastAPI dependencies (Annotated type aliases)."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Final, cast, overload

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    InternalError,
    LanceNamespace,
    PermissionDeniedError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import run_context
from catalog.core.base_judge import BaseJudge, GovernedStorage
from catalog.core.config import Settings, StorePlane, get_settings
from catalog.core.identifiers import is_spelled_as_a_uuid, parse_identifier, transaction_table
from catalog.core.lineage_emit import LineageEmitter, OriginatorBoundEmitter, is_person_subject
from catalog.core.namespace import NO_WAREHOUSE, NamespaceConnections
from catalog.core.run_context import RunContext
from catalog.core.vending import CredentialVendor
from catalog.services import object_uuids, table_claims, warehouses
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_control import CatalogControl
from catalog.services.table_claims import DoorTable, ResolvedTable
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlUuids
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.governed.settings import FgaSettings
from lakehouse.naming import CONTROL_ID_RE, uuid_of
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.supervision import is_fault
from lakehouse.records import trash, warehouse_records
from lakehouse.records.trash import TrashKind, TrashRecord
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


async def request_settings() -> Settings:
    """The process's settings as a request's dependency: async, so reading the cached settings takes no thread from the
    pool the blocking doors share. ``get_settings`` stays the cached loader every other caller reads; a test hands the
    app its own settings by overriding this function."""
    return get_settings()


SettingsDep = Annotated[Settings, Depends(request_settings)]


async def get_database(request: Request) -> Database:
    """The catalog's database, which the lifespan opened: a door opens its one transaction on it
    (:meth:`Database.writing` or :meth:`Database.reading`) and passes the session down."""
    return app_wire(request, "database", Database)


DatabaseDep = Annotated[Database, Depends(get_database)]


async def get_turn_reads(request: Request) -> ThreadSet:
    """The threads a door's wait for a table's commit turn reads the turn record on, which the lifespan built and ends
    (:meth:`catalog.services.table_claims.DoorTable.wait_for_turn_in_loop`)."""
    return app_wire(request, "turn_reads", ThreadSet)


TurnReadsDep = Annotated[ThreadSet, Depends(get_turn_reads)]


#: What ``getattr`` answers for a wire the lifespan never set, told apart from the ``None`` a lifespan sets for "off".
_UNSET: Final = sentinel("_UNSET")


@overload
def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T]) -> T: ...


@overload
def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T], *, none_is_off: bool) -> T | None: ...


def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T], *, none_is_off: bool = False) -> T | None:
    """What the lifespan wired onto ``app.state`` as ``name``: an emitter, the credential vendor, the connections.

    Off is what a setting says, and the lifespan wires the explicit off object for it (`catalog.main._build`), so a
    missing wire is a catalog that did not start the way it serves, never "off" ([[XC-219]]; `decisions.wired` states
    the same rule for the authorization client, [[LH-237]]). Read as off, a write would commit, announce to nobody and
    answer 200, and an event never emitted is one no notifier can repair. The ERROR line names the wire, since the
    caller's 500 is redacted.

    ``none_is_off`` names a wire whose off value the lifespan sets as ``None`` (the bus of a process the chart names no
    bus, the signing holder of a catalog that does not sign, the authorization client with authorization off): there
    ``None`` is the answer, and only a wire never set is the fault. A request reads it through its ``Request``; a
    background task or a tick, which has none of its own, through the app.

    ``kind`` names what the lifespan wires there, for the reader's type; it is not checked, so a test may wire a
    stand-in of its own.

    Raises:
        InternalError: Nothing is wired as ``name``, or ``None`` is, where ``None`` is not that wire's off value.
    """
    state = owner.state if isinstance(owner, FastAPI) else owner.app.state
    wire = getattr(state, name, _UNSET)
    if wire is _UNSET or (wire is None and not none_is_off):
        log.error("missing_wire", extra={"wire": name})
        raise InternalError(f"the catalog has no {name} wired: its lifespan did not build it")
    return cast("T | None", wire)


class ServedWarehouse(BaseModel):
    """Where a warehouse's names are served from, whether every operation beneath it is suspended, and its tenant."""

    model_config = ConfigDict(frozen=True)

    root_uri: str
    #: The object store the root is reached at; ``None`` is the estate's ([[LH-067]]).
    endpoint: str | None = None
    deactivated: bool = False
    #: The project that owns the warehouse; ``None`` for the estate's own, which no project owns.
    project: str | None = None


async def _resolve_warehouse_root(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where warehouse ``warehouse_id`` is served from (:func:`_read_warehouse_root`), read once per request.

    A request resolves a warehouse once and every later resolution of it in the same request reads that answer: a
    listing of N tables resolves each through its first segment, and N reads of one warehouse record per listing grew
    with the namespace. Live across requests, so a deactivation is in force from the next request.
    """
    roots: dict[str, ServedWarehouse] | None = getattr(request.state, _REQUEST_ROOTS, None)
    if roots is None:
        roots = {}
        setattr(request.state, _REQUEST_ROOTS, roots)
    if (resolved := roots.get(warehouse_id)) is not None:
        return resolved
    resolved = await _read_warehouse_root(request, settings, warehouse_id)
    if resolved is not None:
        roots[warehouse_id] = resolved
    return resolved


#: Where :func:`_resolve_warehouse_root` keeps the roots a request resolved, on that request's own state.
_REQUEST_ROOTS = "warehouse_roots"


async def _read_warehouse_root(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where the warehouse a name's first segment names is served from ([[LH-593]], ADR 0206), or ``None``.

    The estate's own warehouse is served from ``settings.root`` and has no row. ``None`` is a first segment that names no
    warehouse that stands: its names are served from no catalog (:data:`catalog.core.namespace.NO_WAREHOUSE`), so a caller
    is answered for one exactly as for any absent name and learns nothing about which warehouses exist.

    The endpoint rides along because the same row answers it ([[LH-067]]), and the connection builder judges it
    ([[LH-205]]). A deactivated warehouse is answered as one: who is told so is the reader's to decide
    (:func:`require_active_warehouse`), since the status is itself something a caller holding nothing must not learn.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer. Reading that as "no such warehouse" would answer a
            tenant's name as absent on an outage.
    """
    if warehouse_id == settings.estate_warehouse:
        return ServedWarehouse(root_uri=settings.root)
    if not names_a_registered_warehouse(warehouse_id):
        return None
    async with app_wire(request, "database", Database).reading() as session:
        record = await warehouse_records.get_warehouse(session, warehouse_id)
    if record is None:
        return None
    return ServedWarehouse(root_uri=record.root_uri, endpoint=record.endpoint, deactivated=record.is_deactivated, project=record.project)


def names_a_registered_warehouse(warehouse_id: str) -> bool:
    """Whether ``warehouse_id`` is spelled as a registered warehouse's id may be; the estate's own is judged by its caller."""
    return CONTROL_ID_RE.fullmatch(warehouse_id) is not None


async def require_active_warehouse(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where warehouse ``warehouse_id`` is served from, refusing one that is deactivated; ``None`` for no warehouse.

    Raises:
        PermissionDeniedError: The warehouse is deactivated, which suspends every operation beneath it. The status
            is read on every request, so a deactivation is in force from the next one.
    """
    served = await _resolve_warehouse_root(request, settings, warehouse_id)
    if served is not None and served.deactivated:
        raise PermissionDeniedError(f"warehouse {warehouse_id!r} is deactivated (quarantined); operations beneath it are suspended until it is reactivated")
    return served


async def namespace_for_root(
    request: Request, settings: Settings, root_uri: str, *, endpoint: str | None = None, plane: StorePlane = "metadata"
) -> LanceNamespace:
    """The (cached) namespace connection rooted at ``root_uri`` — one per warehouse bucket.

    PUBLIC on purpose — the warehouse/namespace lifecycle endpoints resolve bucket-rooted connections
    through it — and every caller must pair it with a warehouse deactivation-status gate, or a
    quarantined warehouse's bucket stays reachable through that caller.

    KEYED ON ``(root, endpoint)``, not on the root alone ([[LH-067]]). A root is immutable but an
    endpoint is caller-owned and may be corrected, and a root-only key would serve the connection built
    against the OLD store for the life of the process — an open against the wrong endpoint, which reads
    as a missing table rather than as stale configuration. And on the key pair in force, so a rotation
    builds anew ([[XC-082]], :class:`catalog.core.namespace.NamespaceConnections`). In the threadpool,
    because a build reaches the store."""
    return await run_in_threadpool(partial(_connections(request).connection, settings, root=root_uri, endpoint=endpoint, plane=plane))


async def estate_namespace(request: Request, settings: Settings) -> LanceNamespace:
    """The connection rooted at the estate's own root, under the key pair in force. In the threadpool, as above."""
    return await run_in_threadpool(_connections(request).connection, settings)


def _connections(request: Request) -> NamespaceConnections:
    """The connections the lifespan published on ``app.state``."""
    return app_wire(request, "connections", NamespaceConnections)


async def get_namespace(request: Request, settings: SettingsDep) -> LanceNamespace:
    """The directory catalog this request's ``{id}`` is served from: its first segment's warehouse ([[LH-593]]).

    Settings come by injection, never by calling the provider: FastAPI keys ``app.dependency_overrides`` on the
    dependency callable, so a body call would opt this dependency out of an override every ``SettingsDep`` route takes.
    """
    return await _catalog_at(request, settings, await _route_for(request, settings))


async def _catalog_at(request: Request, settings: Settings, served: ServedWarehouse | None) -> LanceNamespace:
    """The directory catalog a warehouse is ``served`` from, or the one that holds nothing.

    A first segment naming no warehouse is never read in the estate's own catalog: a row standing there under that
    segment would answer for it, with every table beneath it.
    """
    if served is None:
        return NO_WAREHOUSE
    if served.root_uri == settings.root:
        return await estate_namespace(request, settings)
    return await namespace_for_root(request, settings, served.root_uri, endpoint=served.endpoint)


async def _route_for(request: Request, settings: Settings) -> ServedWarehouse | None:
    """Where this request's ``{id}`` is served from, or ``None`` when its first segment names no warehouse.

    A collection route carries no id, and the root namespace's id is the delimiter alone, which parses to no segment:
    both are served from the estate's own catalog.
    """
    object_id = request.path_params.get("id")
    segments = parse_identifier(object_id) if object_id else []
    if not segments:
        return ServedWarehouse(root_uri=settings.root)
    return await require_active_warehouse(request, settings, segments[0])


async def get_namespace_root(request: Request, settings: SettingsDep) -> str:
    """The root the request's namespace connection is rooted at: its warehouse's.

    The register door needs it to judge a location it has not attached yet ([[LH-279]]): the backend
    resolves a relative location against exactly this root, so the location-exclusivity rule has to
    ask the same one. Resolved through the same routing as :func:`get_namespace`, so the two cannot
    disagree about which root a request lands in.
    """
    resolved = await _route_for(request, settings)
    return settings.root if resolved is None else resolved.root_uri


NamespaceRootDep = Annotated[str, Depends(get_namespace_root)]


async def namespace_for_warehouse(request: Request, settings: Settings, warehouse_id: str) -> LanceNamespace:
    """The directory catalog of ONE warehouse, for a caller holding a name rather than a request ``{id}``.

    A collection route (``GET /v1/table``) and a tick carry no ``{id}`` for :func:`get_namespace` to route by, so they
    resolve each name's first segment here, through the same lookup and connection cache the id routes use.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
    """
    return await _catalog_at(request, settings, await require_active_warehouse(request, settings, warehouse_id))


async def namespace_for_table(request: Request, settings: Settings, segments: list[str]) -> LanceNamespace:
    """The directory catalog the table ``segments`` names lives in, for a caller holding a table's name (a location
    claim's holder): its first segment's warehouse's, or the estate's own for a name of one segment.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
    """
    if len(segments) > 1:
        return await namespace_for_warehouse(request, settings, segments[0])
    return await estate_namespace(request, settings)


NamespaceDep = Annotated[LanceNamespace, Depends(get_namespace)]


def declared_base_judge(settings: Settings, database: Database) -> BaseJudge:
    """The judge every door and the lifespan judge a declared base with: governed storage is the catalog's roots and the
    buckets the warehouse registry holds."""
    return BaseJudge.from_settings(settings, database, held=partial(_bucket_held, database))


def governed_storage(settings: Settings, database: Database) -> GovernedStorage:
    """The storage the catalog governs, as :func:`declared_base_judge` reads it: its roots and the registry's buckets."""
    return GovernedStorage.from_settings(settings, held=partial(_bucket_held, database))


def _bucket_held(database: Database, bucket: str) -> bool:
    """Whether a warehouse holds ``bucket``, a deleted one whose bucket keeps its bytes included, asked from the thread a
    judge runs on. A create's claim holds it for no warehouse yet, so it governs nothing beneath it."""
    return database.read_blocking(partial(_holds, bucket=bucket))


async def _holds(session: AsyncSession, *, bucket: str) -> bool:
    holder = await warehouses.bucket_holder(session, bucket)
    return holder is not None and not holder.is_claim


def warehouse_object(settings: FgaSettings, warehouse_id: str) -> str | None:
    """The FGA object the warehouse a name's first segment names is governed as, or ``None`` for a segment no warehouse id can be."""
    if warehouse_id == settings.estate_warehouse:
        return settings.fga_default_warehouse_object
    return fga_ids.warehouse_object(warehouse_id) if names_a_registered_warehouse(warehouse_id) else None


class Resolver:
    """The objects a request's names are governed as, each name resolved once per request (ADR 0173 §7, [[LH-524]]).

    A door is addressed by name and its grants are held by the uuid that name resolves to, so the router's authorization,
    the write judge and the door itself read ONE resolution of a name: a rename or a re-create landing between two
    resolutions would have the door act on a table other than the one it authorized. Each name is resolved through the
    connection of the warehouse its first segment names, the one :func:`get_namespace` builds for the request's own ``{id}``.
    """

    def __init__(self, request: Request, settings: Settings) -> None:
        self._request = request
        self._settings = settings
        self._tables: dict[tuple[str, ...], ResolvedTable] = {}
        self._namespaces: dict[tuple[str, ...], dict[str, str] | None] = {}
        self._trashed: dict[tuple[str, tuple[str, ...]], list[TrashRecord]] = {}
        self._admitted: dict[tuple[str, tuple[str, ...]], list[TrashRecord]] = {}

    @property
    def request(self) -> Request:
        """The request whose names this resolves."""
        return self._request

    @property
    def settings(self) -> Settings:
        """The settings the request is served under."""
        return self._settings

    async def _connection(self, segments: list[str]) -> LanceNamespace:
        # A deactivated warehouse's names still resolve here: the router asks OpenFGA about the object a name
        # resolves to before anyone is told the warehouse is suspended (`route_guard.authorize`), so a caller holding
        # nothing on it is answered as for any other name.
        return await _catalog_at(self._request, self._settings, await _resolve_warehouse_root(self._request, self._settings, segments[0]))

    async def project_of(self, warehouse_id: str) -> str | None:
        """The tenant owning warehouse ``warehouse_id``, or ``None`` for the estate's own warehouse or an id no warehouse
        holds: a name's project is its first segment's warehouse's ([[LH-593]]), read as the request routes it."""
        served = await _resolve_warehouse_root(self._request, self._settings, warehouse_id)
        return served.project if served is not None else None

    async def warehouse_root(self, warehouse_id: str) -> str | None:
        """The root warehouse ``warehouse_id`` is served from, read as the request routes it; ``None`` for an id no
        warehouse that stands holds."""
        served = await _resolve_warehouse_root(self._request, self._settings, warehouse_id)
        return served.root_uri if served is not None else None

    async def require_active_warehouse(self, warehouse_id: str) -> None:
        """Refuse a name in a deactivated warehouse, asked once the caller is known to be admitted at the door.

        Raises:
            PermissionDeniedError: The warehouse is deactivated.
        """
        await require_active_warehouse(self._request, self._settings, warehouse_id)

    async def database(self) -> Database:
        """The catalog's database, which a table's row is read from."""
        return await get_database(self._request)

    async def table(self, segments: list[str], *, ns: LanceNamespace | None = None) -> ResolvedTable:
        """The table ``segments`` names, resolved to its location and the row holding it (``ns``: the connection to read it through)."""
        key = tuple(segments)
        if not segments:
            return ResolvedTable(segments=[])
        if key not in self._tables:
            connection = ns if ns is not None else await self._connection(segments)
            self._tables[key] = await run_in_threadpool(table_claims.resolve, connection, await get_database(self._request), list(segments))
        return self._tables[key]

    async def table_now(self, segments: list[str]) -> ResolvedTable:
        """The table ``segments`` names as the store holds it now, resolved afresh: for a judgement that orders its own
        reads, which this request's earlier resolution of the name would not."""
        return await run_in_threadpool(table_claims.resolve, await self._connection(segments), await get_database(self._request), list(segments))

    async def namespace_properties(self, segments: list[str], *, ns: LanceNamespace | None = None) -> dict[str, str] | None:
        """The properties of the namespace ``segments`` names, or ``None`` when no namespace has that name (``ns``: the
        connection to read it through): its uuid and the run rule it declares, which the router, the write judge and an
        event's uuids read from this one description."""
        key = tuple(segments)
        if key not in self._namespaces:
            connection = ns if ns is not None else await self._connection(segments)
            self._namespaces[key] = await run_in_threadpool(object_uuids.namespace_properties, connection, list(segments))
        return self._namespaces[key]

    async def namespace_uuid(self, segments: list[str], *, ns: LanceNamespace | None = None) -> str | None:
        """The uuid of the namespace ``segments`` names, or ``None`` when no namespace has that name (or for the root)
        (``ns``: the connection to read it through).

        Raises:
            UnidentifiedNamespaceError: The namespace carries no uuid, which no door leaves.
        """
        if not segments:
            return None
        properties = await self.namespace_properties(segments, ns=ns)
        return None if properties is None else object_uuids.recorded_namespace_uuid(properties, list(segments))

    async def namespace_uuid_now(self, segments: list[str]) -> str | None:
        """:meth:`namespace_uuid` as the store holds it now, read afresh: for a judgement of a change this request's
        earlier read of the name may predate."""
        properties = await run_in_threadpool(object_uuids.namespace_properties, await self._connection(segments), list(segments))
        return None if properties is None else object_uuids.recorded_namespace_uuid(properties, list(segments))

    async def object(self, kind: str, segments: list[str]) -> str | None:
        """The FGA object ``kind`` ``segments`` names (``table:<uuid>``, ``namespace:<uuid>``), or ``None`` when nothing has that name.

        A namespace name of one segment is a warehouse ([[LH-593]]), governed as ``warehouse:<id>`` whether or not one
        is registered under it: asked about a warehouse that is not there, OpenFGA answers as it does for one the
        caller holds nothing on.

        Raises:
            UnidentifiedObjectError: The object carries no uuid, which no door leaves.
        """
        if kind == "table":
            resolved = await self.table(segments)
            return None if resolved.location is None else fga_ids.table_object(resolved.require_uuid())
        if len(segments) == 1:
            return warehouse_object(self._settings, segments[0])
        uuid = await self.namespace_uuid(segments)
        return None if uuid is None else fga_ids.namespace_object(uuid)

    async def trashed(self, kind: TrashKind, segments: list[str]) -> list[TrashRecord]:
        """The trash records of every ``kind`` object dropped under the name ``segments``, oldest drop first (ADR 0173 §9).

        A trash door stays addressed by name, and several dropped objects may have held it: the request's ``?uuid=``
        names one, and then only its record is among them.
        """
        key = (kind, tuple(segments))
        if key not in self._trashed:
            canonical = fga_ids.canonical_object_id(segments)
            async with (await get_database(self._request)).reading() as session:
                records = await trash.named(session, canonical, kind=kind)
            wanted = self._request.query_params.get("uuid")
            self._trashed[key] = [record for record in records if wanted in (None, record.uuid)]
        return self._trashed[key]

    async def trashed_as_transaction(self, segments: list[str]) -> list[TrashRecord]:
        """The trash record a transaction id ``<table id>$<uuid>`` names: a recoverable drop's (ADR 0146), or none.

        A drop that keeps its bytes for the purge answers its record's uuid as the spec's transaction id, so its deletion
        is tracked through DescribeTransaction on the dropped table's name.
        """
        if len(segments) < 2:
            return []
        return [record for record in await self.trashed("table", segments[:-1]) if record.uuid == segments[-1]]

    def admit_trashed(self, kind: TrashKind, segments: list[str], records: list[TrashRecord]) -> None:
        """Record which of :meth:`trashed` the request's authorization let its caller act on."""
        self._admitted[(kind, tuple(segments))] = records

    async def admitted_trash(self, kind: TrashKind, segments: list[str]) -> list[TrashRecord]:
        """The trashed objects under the name ``segments`` that this request's caller may act on.

        Those the router's authorization admitted, or every one where authorization is off. A request authorization
        admitted none for, with authorization on, acts on none: no door reaches this unauthorized.

        Raises:
            InternalError: Authorization is on and decided nothing about this name's trash.
        """
        key = (kind, tuple(segments))
        if key in self._admitted:
            return self._admitted[key]
        if self._settings.fga_enabled:
            raise InternalError(f"no authorization decided which trashed {kind} under {fga_ids.canonical_object_id(segments)!r} this caller may act on")
        return await self.trashed(kind, segments)


#: A trash door's ``?uuid=``: which of the objects dropped under its name it acts on (ADR 0173 §9, [[LH-525]]). Declared
#: on each trash door for its contract; :meth:`Resolver.trashed` reads it, so the router's authorization and the door
#: judge the same candidates.
TrashedUuidQuery = Annotated[
    str | None, Query(description="The uuid of the dropped object to act on, when several dropped objects held this name; the answer lists them.")
]


async def get_resolver(request: Request, settings: SettingsDep) -> Resolver:
    """This request's :class:`Resolver`: FastAPI solves one dependency once per request, so every reader shares it.

    A coroutine, as every dependency here that only reads what the process already holds is: FastAPI runs a plain
    function in the thread pool, where it queues behind the store calls of every other request ([[XC-204]], measured
    2026-11-24: eleven thread-pool calls for one describe, six of them such dependencies).
    """
    return Resolver(request, settings)


ResolverDep = Annotated[Resolver, Depends(get_resolver)]


async def get_resolved_table(request: Request, ns: NamespaceDep, resolver: ResolverDep) -> ResolvedTable:
    """The table the request's ``{id}`` names, resolved once to its location and that location's claim (ADR 0173 §7).

    The resolution the router's authorization read, when it read one, so a door acting on it never resolves the name
    again.
    """
    return await resolver.table(parse_identifier(request.path_params["id"]), ns=ns)


ResolvedTableDep = Annotated[ResolvedTable, Depends(get_resolved_table)]


async def get_door_table(ns: NamespaceDep, settings: SettingsDep, resolved: ResolvedTableDep, *, database: DatabaseDep) -> DoorTable:
    """The table the request's ``{id}`` resolved to, as a door reading or writing its data or metadata acts on it
    ([[LH-530]]). It reads the catalog's database only where a commit judges what governs it (`DoorTable.contract`), so a
    door that commits nothing does not need the database."""
    return _door_table(ns, settings, resolved, database=database)


def _door_table(ns: LanceNamespace, settings: Settings, resolved: ResolvedTable, *, database: Database) -> DoorTable:
    """A door's table, which records the author of each write it commits (ADR 0187)."""
    return DoorTable(
        ns,
        table_claims.claims_of(settings, database),
        resolved,
        judge=declared_base_judge(settings, database),
        file_commit=door_commit_filer(settings, database),
        database=database,
    )


def door_commit_filer(settings: Settings, database: Database) -> table_claims.CommitFiler | None:
    """What a door files a commit it is about to make with, in the catalog's ``database``
    (`catalog.services.table_claims.commit_filer`); ``None`` where the commit reconciler's timer is off, since nothing
    would read a filing or remove it."""
    return table_claims.commit_filer(database) if settings.commit_reconcile_period_seconds else None


DoorTableDep = Annotated[DoorTable, Depends(get_door_table)]


async def get_transaction_table(ns: NamespaceDep, settings: SettingsDep, resolver: ResolverDep, *, database: DatabaseDep, request: Request) -> DoorTable:
    """The table the request's transaction ``{id}`` (``<table id>$<transaction>``) names, as its door acts on it ([[LH-221]]).

    The resolution the router's authorization read, as for every table door.

    Raises:
        InvalidInputError: The id names no table.
    """
    resolved = await resolver.table(transaction_table(parse_identifier(request.path_params["id"])), ns=ns)
    return _door_table(ns, settings, resolved, database=database)


TransactionTableDep = Annotated[DoorTable, Depends(get_transaction_table)]


async def get_data_namespace(request: Request, settings: SettingsDep, ns: NamespaceDep) -> LanceNamespace:
    """The request's namespace connection under the DATA plane's object-store bounds ([[LH-247]]).

    For the native operations that move rows (`/query`, `count_rows`, inserts, merges, index builds,
    `analyze_plan`): the metadata connection's whole-request bound would cut off a legitimate transfer
    (`CatalogReadBounds`). It is the data twin OF the connection :func:`get_namespace` resolved, found by
    identity, so it follows the same warehouse routing without a second registry read, and a connection
    the catalog did not build (a test's override) is handed back unchanged. The registry itself is a wire
    (:func:`app_wire`), so a catalog with none is refused rather than served on the metadata plane's bounds.
    """
    twin = await run_in_threadpool(_connections(request).data_twin, settings, ns)
    return twin or ns


DataNamespaceDep = Annotated[LanceNamespace, Depends(get_data_namespace)]


async def get_fga_client(request: Request) -> OpenFgaClient | None:
    """The OpenFGA client the lifespan wired (``app.state.fga``), ``None`` where authorization is off.

    One place that knows where the client lives, injected like ``NamespaceDep``. A client never wired is a catalog that
    did not start the way it serves (`app_wire`), never read as off.
    """
    return app_wire(request, "fga", OpenFgaClient, none_is_off=True)


FgaClientDep = Annotated[OpenFgaClient | None, Depends(get_fga_client)]


async def get_storage_options(settings: SettingsDep) -> StorageOptions:
    """Object-store options (S3 credentials, region) for direct pylance access, under the DATA plane's bounds.

    Every door opens its pylance handle with these and reads or writes rows through it, and a handle's
    object-store bounds are fixed when it opens, so they are the data plane's (`CatalogReadBounds`). A
    door's first store call is the metadata connection's describe, which finds a silent store first.
    """
    return settings.storage_options(plane="data")


StorageOptionsDep = Annotated[StorageOptions, Depends(get_storage_options)]


#: The longest an originator claim may be. A notifier keys a recipient's durable state by it, so an unbounded
#: header would be an unbounded key in somebody else's durable state.
_MAX_ORIGINATOR = 128


def originator_hint(raw: str | None) -> str | None:
    """Reduce a caller-supplied ``x-lance-originator`` header to a person's subject, or ``None``.

    A TARGETING hint and nothing else: it never authorizes, because a notifier re-derives
    every recipient's visibility at delivery, so at worst a forged value puts a row in an inbox whose
    owner can already see the run's outputs. That is what makes an unverified header sound here — and
    it is also why the value must still be a PERSON. A userset (``role:<id>#assignee``), a wildcard, a
    ``user:``-prefixed object id and a role literal each address either everyone or nobody; the estate
    has addressed a recipient literally named ``*`` before.

    Dropped rather than coerced, on the same reasoning the project facet uses: an omitted originator
    reaches the author and no one else, while a repaired one could reach the wrong person.
    """
    if raw is None:
        return None
    value = raw.strip()
    if not value or len(value) > _MAX_ORIGINATOR:
        return None
    return value if is_person_subject(value) else None


async def get_lineage_emitter(
    request: Request,
    x_lance_originator: Annotated[str | None, Header()] = None,
) -> LineageEmitter:
    """The lineage emitter built in the app lifespan, bound to THIS request's originator claim.

    The emitter is app-scoped and shared by every concurrent request; the claim is per-request. Binding
    them in a frozen wrapper keeps the transport shared without letting one caller's identity ride onto
    another caller's event.
    """
    return OriginatorBoundEmitter(inner=app_wire(request, "lineage_emitter", LineageEmitter), originator=originator_hint(x_lance_originator))


LineageEmitterDep = Annotated[LineageEmitter, Depends(get_lineage_emitter)]


async def get_run(request: Request) -> RunContext | None:
    """The run the request's spec Context names (:mod:`catalog.core.run_context`), or ``None``.

    Read from the request rather than declared as ``Header`` parameters, so the Context headers stay out of the
    spec operations' published contract.
    """
    return run_context.from_headers(request.headers)


RunDep = Annotated[RunContext | None, Depends(get_run)]


class ObjectUuids:
    """Reads the uuids a door's events name a table or namespace by (ADR 0173 §10), through the connection of its first segment's warehouse.

    Per request, because the routing is: an event names inputs that may live in another warehouse than the table the
    door wrote. Every namespace is read as the request's ``resolver`` described it, so one request's events name each
    namespace by one reading, the one its doors were judged on. Best-effort like the events it serves: what cannot be read
    is ``None``, and nothing raises into a door whose act has already happened.
    """

    def __init__(self, request: Request, settings: Settings, *, resolver: Resolver) -> None:
        self._request = request
        self._settings = settings
        self._resolver = resolver

    async def _connection(self, segments: list[str]) -> LanceNamespace | None:
        try:
            return await namespace_for_warehouse(self._request, self._settings, segments[0])
        except BaseException as exc:  # noqa: BLE001 — an unroutable namespace is a uuid the event goes without, a native panic too
            if not is_fault(exc):
                raise
            log.info("event_uuids_unrouted", extra={"segments": segments, "error": str(exc)[:300]})
            return None

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        """A table's uuid and its namespace's: ``uuid`` when the door resolved one, else the row at ``location``, else the name's."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return DatasetUuids(table_uuid=uuid)
        database = await get_database(self._request)
        table_uuid = uuid or await run_in_threadpool(partial(object_uuids.table_uuid, ns, database, segments, location=location))
        return DatasetUuids(table_uuid=table_uuid, namespace_uuid=await self._namespace_uuid(segments[:-1], ns=ns))

    async def _namespace_uuid(self, segments: list[str], *, ns: LanceNamespace) -> str | None:
        """The uuid of the namespace ``segments`` names, as the request described it (``ns``: the connection to read it
        through), or ``None`` for the root, a warehouse's own name, a namespace that is gone, or a failed read.

        A one-segment name is a warehouse ([[LH-593]]), governed as ``warehouse:<id>``: the uuid its row in its own catalog
        carries names no object an event's reader could look up, so an event names none for it.
        """
        if len(segments) < 2:
            return None
        try:
            properties = await self._resolver.namespace_properties(segments, ns=ns)
        except BaseException as exc:  # noqa: BLE001 — an event is announced without what it cannot read, a native panic too
            if not is_fault(exc):
                raise
            log.info("event_namespace_uuid_unread", extra={"namespace": segments, "error": str(exc)[:300]})
            return None
        return uuid_of(properties)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        """The incarnation of the table's ``branch`` now, read off the location its name resolves to; ``None`` when unread."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return None
        try:
            resolved = await run_in_threadpool(table_claims.resolve, ns, await get_database(self._request), segments)
        except BaseException as exc:  # noqa: BLE001 — an unresolved input is an incarnation the event goes without, a native panic too
            if not is_fault(exc):
                raise
            log.info("event_branch_identifier_unresolved", extra={"segments": segments, "error": str(exc)[:300]})
            return None
        if resolved.location is None:
            return None
        # `tables.versions.branch_identifier` reads best-effort and answers None on any failure, so this raises nothing.
        return await run_in_threadpool(versions.branch_identifier, resolved.location, self._settings.storage_options(plane="data"), segments, branch=branch)

    async def namespace(self, segments: list[str]) -> ControlUuids:
        """A namespace's uuid and its parent namespace's."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return ControlUuids()
        return ControlUuids(object_uuid=await self._namespace_uuid(segments, ns=ns), namespace_uuid=await self._namespace_uuid(segments[:-1], ns=ns))

    async def namespace_of(self, name: str) -> str | None:
        """The uuid of the namespace the table or namespace ``name`` is in; ``None`` for a warehouse's own name or a failed read."""
        segments = [segment for segment in parse_identifier(name) if segment][:-1]
        ns = await self._connection(segments) if segments else None
        return None if ns is None else await self._namespace_uuid(segments, ns=ns)


async def get_object_uuids(request: Request, settings: SettingsDep, resolver: ResolverDep) -> ObjectUuids:
    """This request's :class:`ObjectUuids`, reading through this request's :class:`Resolver`."""
    return ObjectUuids(request, settings, resolver=resolver)


ObjectUuidsDep = Annotated[ObjectUuids, Depends(get_object_uuids)]


class UuidNamingControlEmitter:
    """The app's control emitter, naming each event's table or namespace by its uuids (ADR 0173 §10, [[LH-524]]).

    A door names a table or namespace by the uuid object it resolved (``object_id``, ``table:<uuid>``) and its name
    (``object_name``). One place rather than every door fills what the door did not set: ``object_uuid`` from
    ``object_id`` when it names a uuid object, and the uuid of the namespace the object is in, read by name after the
    door acted. A door that ends its object or moves it (a drop, a deregister, a rename) reads that uuid before it acts
    and sets it, and it stands. An object no uuid identifies is named by its name ([[LH-534]]) and keeps no ``object_uuid``.

    The namespace's uuid is read through the store, so an event owed in a door's transaction is :meth:`named` before
    that transaction opens; :meth:`owe` and :meth:`seal` fill only what the event's own ``object_id`` says.
    """

    def __init__(self, inner: CatalogControl, uuids: ObjectUuids) -> None:
        self._inner = inner
        self._uuids = uuids

    async def emit(self, event: CatalogControlEvent) -> None:
        await self._inner.emit(await self.named(event))

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        named = _with_own_uuid(event)
        if _names_by_name(named) and named.namespace_uuid is None and named.object_name is not None:
            named = named.model_copy(update={"namespace_uuid": await self._uuids.namespace_of(named.object_name)})
        return named

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        return await self._inner.owe(session, _with_own_uuid(event))

    async def send(self, *owed: OwedEvent | None) -> None:
        await self._inner.send(*owed)

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        return self._inner.seal(_with_own_uuid(event))


def _names_by_name(event: CatalogControlEvent) -> bool:
    """Whether ``event`` names a table or a namespace, by its uuid object and its name."""
    kind = event.object_id.partition(":")[0]
    return kind in ("table", "namespace") and event.object_name is not None


def _with_own_uuid(event: CatalogControlEvent) -> CatalogControlEvent:
    """``event`` with the ``object_uuid`` its own ``object_id`` names, where it names a table or namespace by a uuid."""
    key = event.object_id.partition(":")[2]
    if _names_by_name(event) and event.object_uuid is None and is_spelled_as_a_uuid(key):
        return event.model_copy(update={"object_uuid": key})
    return event


def control_emitter_of(request: Request, uuids: ObjectUuids) -> CatalogControl:
    """The control-plane change-event emitter built in the app lifespan, the off one where emission is off, naming each
    object it announces by its uuid."""
    return UuidNamingControlEmitter(app_wire(request, "control_emitter", CatalogControl), uuids)


async def get_control_emitter(request: Request, uuids: ObjectUuidsDep) -> CatalogControl:
    """:func:`control_emitter_of` the request, as a dependency."""
    return control_emitter_of(request, uuids)


ControlEmitterDep = Annotated[CatalogControl, Depends(get_control_emitter)]


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def get_clock() -> Callable[[], datetime]:
    """The wall clock a door reads a deadline from: the erasure door sets a release's due time by it. A tick is no
    request and takes its own (``catalog.api.ticks.Tick``'s ``clock``), so a test moves a door with an override of this
    and a tick with that argument."""
    return _utc_now


ClockDep = Annotated[Callable[[], datetime], Depends(get_clock)]


async def get_vendor(request: Request) -> CredentialVendor:
    """The credential vendor built in the app lifespan, the Mode B one (no direct credentials) where vending is off."""
    return app_wire(request, "vendor", CredentialVendor)


VendorDep = Annotated[CredentialVendor, Depends(get_vendor)]
