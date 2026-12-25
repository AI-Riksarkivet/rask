"""Shared FastAPI dependencies, and how a name reaches the warehouse it lives in.

A name's first segment is its warehouse. Dependencies that do no blocking work are `async`, because FastAPI runs a plain
function in the thread pool, where it would wait behind every request's store calls.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Final, cast, overload
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    InternalError,
    LanceNamespace,
    LanceNamespaceError,
    PermissionDeniedError,
)
from openfga_sdk import OpenFgaClient
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.core import run_context
from catalog.core.base_judge import BaseJudge, GovernedStorage
from catalog.core.config import Settings, StorePlane, get_settings
from catalog.core.identifiers import is_spelled_as_a_uuid, parse_identifier, transaction_table
from catalog.core.lineage_emit import LineageEmitter, OriginatorBoundEmitter, WarehouseOwner, is_person_subject
from catalog.core.namespace import NO_WAREHOUSE, NamespaceConnections
from catalog.core.run_context import RunContext
from catalog.core.store_endpoint import names_the_estate_store
from catalog.core.vending import CredentialVendor
from catalog.services import object_uuids, roles, table_claims, table_search, warehouses
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_control import CatalogControl
from catalog.services.table_claims import DoorTable, ResolvedTable
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlUuids
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.governed.settings import FgaSettings
from lakehouse.lancekit.base_refs import key_uri, store_of
from lakehouse.naming import CONTROL_ID_RE, uuid_of
from lakehouse.process.supervision import is_fault
from lakehouse.records import trash, warehouse_records
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashKind, TrashRecord
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


async def request_settings() -> Settings:
    """The process's settings. A test overrides this function to give the app its own."""
    return get_settings()


SettingsDep = Annotated[Settings, Depends(request_settings)]


async def get_database(request: Request) -> Database:
    """The catalog's database, opened at startup."""
    return app_wire(request, "database", Database)


DatabaseDep = Annotated[Database, Depends(get_database)]


#: The startup never set the attribute. `None` means that it set the feature off.
_UNSET: Final = sentinel("_UNSET")


@overload
def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T]) -> T: ...


@overload
def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T], *, none_is_off: bool) -> T | None: ...


def app_wire[T](owner: Request | FastAPI, name: str, kind: type[T], *, none_is_off: bool = False) -> T | None:  # noqa: ARG001
    """What the startup put on `app.state` as `name`.

    A missing attribute is an error and never means "off". Taken as off, a write would commit without its event, which
    nothing sends later. Pass `none_is_off` for a feature whose off value is `None`. `kind` only types the result and is
    not checked, so a test may put a stand-in there.

    Raises:
        InternalError: The attribute was never set, or is `None` without `none_is_off`.
    """
    state = owner.state if isinstance(owner, FastAPI) else owner.app.state
    wire = getattr(state, name, _UNSET)
    if wire is _UNSET or (wire is None and not none_is_off):
        log.error("missing_wire", extra={"wire": name})
        raise InternalError(f"the catalog has no {name} wired: its lifespan did not build it")
    return cast("T | None", wire)


class ServedWarehouse(BaseModel):
    """Where a warehouse is served from, whether it is deactivated, and its project."""

    model_config = ConfigDict(frozen=True)

    root_uri: str
    #: The object store of the root. `None` is the catalog's own.
    endpoint: str | None = None
    deactivated: bool = False
    #: `None` for the estate's own warehouse, which no project owns.
    project: str | None = None


async def _resolve_warehouse_root(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where a warehouse is served from, read once per request, so a deactivation takes effect at the next request."""
    roots = _warehouses_read(request)
    if (resolved := roots.get(warehouse_id)) is not None:
        return resolved
    resolved = await _read_warehouse_root(request, settings, warehouse_id)
    if resolved is not None:
        roots[warehouse_id] = resolved
    return resolved


#: The attribute of `request.state` that holds the warehouses the request has resolved.
_REQUEST_ROOTS = "warehouse_roots"


def _warehouses_read(request: Request) -> dict[str, ServedWarehouse]:
    """The warehouses the request has resolved, by id."""
    kept = cast("dict[str, ServedWarehouse] | None", getattr(request.state, _REQUEST_ROOTS, None))  # Starlette's state is untyped
    if kept is None:
        kept = {}
        setattr(request.state, _REQUEST_ROOTS, kept)
    return kept


def _owner_read(request: Request, warehouse_id: str) -> WarehouseOwner | None:
    """Who owns a warehouse the request has resolved; `None` for one it has not."""
    served = _warehouses_read(request).get(warehouse_id)
    return WarehouseOwner(project=served.project) if served is not None else None


async def _read_warehouse_root(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where a warehouse is served from, or `None` when there is no such warehouse.

    The estate's own warehouse is served from `settings.root` and has no row. A deactivated warehouse is returned like any
    other, because a caller with no grants on it must not learn its status.

    Raises:
        ServiceUnavailableError: The database did not answer.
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
    """Whether `warehouse_id` has the spelling of a registered warehouse's id. The estate's own need not have it."""
    return CONTROL_ID_RE.fullmatch(warehouse_id) is not None


async def require_active_warehouse(request: Request, settings: Settings, warehouse_id: str) -> ServedWarehouse | None:
    """Where a warehouse is served from, or `None` when there is no such warehouse.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
        ServiceUnavailableError: The database did not answer.
    """
    served = await _resolve_warehouse_root(request, settings, warehouse_id)
    if served is not None and served.deactivated:
        raise PermissionDeniedError(f"warehouse {warehouse_id!r} is deactivated (quarantined); operations beneath it are suspended until it is reactivated")
    return served


async def namespace_for_root(
    request: Request, settings: Settings, root_uri: str, *, endpoint: str | None = None, plane: StorePlane = "metadata", renewed: bool = False
) -> LanceNamespace:
    """The cached connection to the warehouse at `root_uri`, built again when `renewed`.

    Security: this does not check whether the warehouse is deactivated, so the caller must. The cache is keyed on the
    endpoint as well as the root, because a warehouse's endpoint can be corrected.
    """
    return await run_in_threadpool(partial(_connections(request).connection, settings, root=root_uri, endpoint=endpoint, plane=plane, renewed=renewed))


async def estate_namespace(request: Request, settings: Settings) -> LanceNamespace:
    """The cached connection to the estate's own root."""
    return await run_in_threadpool(_connections(request).connection, settings)


def _connections(request: Request) -> NamespaceConnections:
    return app_wire(request, "connections", NamespaceConnections)


async def get_namespace(request: Request, settings: SettingsDep) -> LanceNamespace:
    """The connection to the warehouse of the request's `{id}`.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
        ServiceUnavailableError: The database did not answer.
    """
    return await _catalog_at(request, settings, await _route_for(request, settings))


async def _catalog_at(request: Request, settings: Settings, served: ServedWarehouse | None) -> LanceNamespace:
    """The connection to a warehouse, or for `None` one that holds nothing, so the name is answered as absent.

    The estate's own root would be wrong there: a row in it under that name would answer for a warehouse that does not
    exist.
    """
    if served is None:
        return NO_WAREHOUSE
    if served.root_uri == settings.root:
        return await estate_namespace(request, settings)
    return await namespace_for_root(request, settings, served.root_uri, endpoint=served.endpoint)


async def _route_for(request: Request, settings: Settings) -> ServedWarehouse | None:
    """The warehouse of the request's `{id}`, or `None` when there is none.

    A route without an id, and the root namespace, are served from the estate's own root.
    """
    object_id = request.path_params.get("id")
    segments = parse_identifier(object_id) if object_id else []
    if not segments:
        return ServedWarehouse(root_uri=settings.root)
    return await require_active_warehouse(request, settings, segments[0])


async def get_namespace_root(request: Request, settings: SettingsDep) -> str:
    """The root of the request's warehouse, against which the backend resolves a relative location."""
    resolved = await _route_for(request, settings)
    return settings.root if resolved is None else resolved.root_uri


NamespaceRootDep = Annotated[str, Depends(get_namespace_root)]


async def namespace_for_warehouse(request: Request, settings: Settings, warehouse_id: str) -> LanceNamespace:
    """The connection to one warehouse, for a caller that has its id and no request `{id}`.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
        ServiceUnavailableError: The database did not answer.
    """
    return await _catalog_at(request, settings, await require_active_warehouse(request, settings, warehouse_id))


async def namespace_for_table(request: Request, settings: Settings, segments: list[str]) -> LanceNamespace:
    """The connection to a table's warehouse, or to the estate's own root for a name of one segment.

    Raises:
        PermissionDeniedError: The warehouse is deactivated.
        ServiceUnavailableError: The database did not answer.
    """
    if len(segments) > 1:
        return await namespace_for_warehouse(request, settings, segments[0])
    return await estate_namespace(request, settings)


NamespaceDep = Annotated[LanceNamespace, Depends(get_namespace)]


def declared_base_judge(settings: Settings, database: Database) -> BaseJudge:
    """What decides whether a table may declare a base, given the storage the catalog governs."""
    return BaseJudge.from_settings(settings, database, held=partial(_bucket_held, database))


def governed_storage(settings: Settings, database: Database) -> GovernedStorage:
    """The storage the catalog governs: its own roots and every registered warehouse's bucket."""
    return GovernedStorage.from_settings(settings, held=partial(_bucket_held, database))


def _bucket_held(database: Database, bucket: str) -> bool:
    """Whether a warehouse holds `bucket`. Blocking, so call it from a worker thread.

    True also for a deleted warehouse whose files remain, and false while a warehouse is only being created on it.
    """
    return database.read_blocking(partial(_holds, bucket=bucket))


async def _holds(session: AsyncSession, *, bucket: str) -> bool:
    holder = await warehouses.bucket_holder(session, bucket)
    return holder is not None and not holder.is_claim


def warehouse_object(settings: FgaSettings, warehouse_id: str) -> str | None:
    """The OpenFGA object of a warehouse, registered or not, or `None` for a string that cannot be a warehouse's id."""
    if warehouse_id == settings.estate_warehouse:
        return settings.fga_default_warehouse_object
    return fga_ids.warehouse_object(warehouse_id) if names_a_registered_warehouse(warehouse_id) else None


class Resolver:
    """Resolves names to objects, each name once per request.

    Security: a request must resolve every name through this. Requests give names and grants are held by uuid, so if a
    name were resolved twice, a rename in between would make the request act on another table than it was authorized on.
    """

    def __init__(self, request: Request, settings: Settings) -> None:
        self._request = request
        self._settings = settings
        self._tables: dict[tuple[str, ...], ResolvedTable] = {}
        self._settled: dict[str, TableRow] = {}
        self._namespaces: dict[tuple[str, ...], dict[str, str] | None] = {}
        self._trashed: dict[tuple[str, tuple[str, ...]], list[TrashRecord]] = {}
        self._admitted: dict[tuple[str, tuple[str, ...]], list[TrashRecord]] = {}
        self._answers: dict[tuple[str, str], bool] = {}

    @property
    def request(self) -> Request:
        """The request whose names this resolves."""
        return self._request

    @property
    def settings(self) -> Settings:
        """The settings the request is served under."""
        return self._settings

    async def _connection(self, segments: list[str]) -> LanceNamespace:
        # A deactivated warehouse is not refused here: only a caller that OpenFGA admits may learn that it is.
        return await _catalog_at(self._request, self._settings, await _resolve_warehouse_root(self._request, self._settings, segments[0]))

    async def project_of(self, warehouse_id: str) -> str | None:
        """The project of a warehouse, or `None` for the estate's own or when there is no such warehouse."""
        served = await _resolve_warehouse_root(self._request, self._settings, warehouse_id)
        return served.project if served is not None else None

    async def warehouse_root(self, warehouse_id: str) -> str | None:
        """The root of a warehouse, or `None` when there is no such warehouse."""
        served = await _resolve_warehouse_root(self._request, self._settings, warehouse_id)
        return served.root_uri if served is not None else None

    async def require_active_warehouse(self, warehouse_id: str) -> None:
        """Refuse a deactivated warehouse. Call it only after the caller is authorized, since the refusal tells its status.

        Raises:
            PermissionDeniedError: The warehouse is deactivated.
            ServiceUnavailableError: The database did not answer.
        """
        await require_active_warehouse(self._request, self._settings, warehouse_id)

    async def database(self) -> Database:
        """The catalog's database."""
        return await get_database(self._request)

    async def table(self, segments: list[str], *, ns: LanceNamespace | None = None) -> ResolvedTable:
        """The table's location and row. `ns` is the connection to read through, when the caller has one."""
        key = tuple(segments)
        if not segments:
            return ResolvedTable(segments=[])
        if key not in self._tables:
            connection = ns if ns is not None else await self._connection(segments)
            self._tables[key] = await run_in_threadpool(table_claims.resolve, connection, await get_database(self._request), list(segments))
        return self._tables[key]

    async def read_settled_tables(self, named: Iterable[Sequence[str]]) -> None:
        """Read the rows of many tables in one statement, so that `table_uuid` and `table_location` need no store for them.

        A table's row holds its name, so a name held by one standing row that owes no step is that row's table. Any other
        name is still resolved by itself: a row that owes a step may be changing its name, two rows can hold one name while
        a table is made or moved, and a name no row holds is a table no uuid identifies.
        """
        if not (names := {fga_ids.canonical_object_id(list(segments)) for segments in named}):
            return
        async with (await get_database(self._request)).reading() as session:
            self._settled |= await table_search.settled_by_name(session, names)

    async def table_uuid(self, segments: list[str]) -> str | None:
        """The table's uuid, or `None` when no table has the name.

        Raises:
            UnidentifiedTableError: The table has no uuid.
        """
        if (row := self._settled.get(fga_ids.canonical_object_id(segments))) is not None:
            return row.uuid
        resolved = await self.table(segments)
        return None if resolved.location is None else resolved.require_uuid()

    async def table_location(self, segments: list[str]) -> str | None:
        """Where the table's files are, or `None` when no table has the name."""
        row = self._settled.get(fga_ids.canonical_object_id(segments))
        if row is not None and (root := await self.warehouse_root(segments[0])) is not None:
            return key_uri(store_of(root), row.path)
        return (await self.table(segments)).location

    async def table_now(self, segments: list[str]) -> ResolvedTable:
        """Like `table`, but read now and not from what the request resolved before."""
        return await run_in_threadpool(table_claims.resolve, await self._connection(segments), await get_database(self._request), list(segments))

    async def unless_bucket_missing[T](self, segments: list[str], read: Awaitable[T], *, absent: T) -> T:
        """The answer of `read`, a reading of the name `segments`, or `absent` where the name's bucket does not exist.

        Only for settling what a stopped request left: no name in such a bucket leads anywhere, and a reading that failed
        each time would never be settled. A request is told of the failure instead.

        Raises:
            Exception: What `read` raised, unless the store itself says that the bucket does not exist.
        """
        try:
            return await read
        except (LanceNamespaceError, OSError) as exc:
            served = await _resolve_warehouse_root(self._request, self._settings, segments[0]) if segments else None
            if served is None or not names_the_estate_store(served.endpoint, estate=self._settings.s3_endpoint):
                raise
            if not await run_in_threadpool(warehouses.is_in_a_missing_bucket, served.root_uri, self._settings.storage_options()):
                raise
            log.warning("name_judged_in_a_missing_bucket", extra={"segments": segments, "error": type(exc).__name__})
            return absent

    async def namespace_properties(self, segments: list[str], *, ns: LanceNamespace | None = None) -> dict[str, str] | None:
        """The namespace's properties, with its uuid and run rule among them, or `None` when no namespace has the name."""
        key = tuple(segments)
        if key not in self._namespaces:
            connection = ns if ns is not None else await self._connection(segments)
            self._namespaces[key] = await run_in_threadpool(object_uuids.namespace_properties, connection, list(segments))
        return self._namespaces[key]

    def hide_namespace(self, segments: list[str]) -> None:
        """Resolve the name to nothing for the rest of the request, whether or not a namespace the caller cannot see has it."""
        self._namespaces[tuple(segments)] = None

    async def namespace_uuid(self, segments: list[str], *, ns: LanceNamespace | None = None) -> str | None:
        """The namespace's uuid, or `None` for the root and when no namespace has the name.

        Raises:
            UnidentifiedNamespaceError: The namespace has no uuid.
        """
        if not segments:
            return None
        properties = await self.namespace_properties(segments, ns=ns)
        return None if properties is None else object_uuids.recorded_namespace_uuid(properties, list(segments))

    async def ancestor_uuids(self, segments: list[str]) -> list[str]:
        """The uuids of the namespaces above a table, outermost first.

        Raises:
            UnidentifiedNamespaceError: One of them has no uuid.
        """
        uuids = [await self.namespace_uuid(segments[:depth]) for depth in range(1, len(segments))]
        return [uuid for uuid in uuids if uuid is not None]

    async def namespace_uuid_now(self, segments: list[str]) -> str | None:
        """Like `namespace_uuid`, but read now and not from what the request resolved before."""
        properties = await run_in_threadpool(object_uuids.namespace_properties, await self._connection(segments), list(segments))
        return None if properties is None else object_uuids.recorded_namespace_uuid(properties, list(segments))

    async def object(self, kind: str, segments: list[str]) -> str | None:
        """The OpenFGA object of a table or namespace, or `None` when nothing has the name.

        A namespace of one segment is a warehouse, and gets its object even when no such warehouse exists. OpenFGA then
        answers as for one the caller has no grants on, so the caller cannot tell the two apart.

        Raises:
            UnidentifiedObjectError: The object has no uuid.
        """
        if kind == "table":
            table = await self.table_uuid(segments)
            return None if table is None else fga_ids.table_object(table)
        if len(segments) == 1:
            return warehouse_object(self._settings, segments[0])
        uuid = await self.namespace_uuid(segments)
        return None if uuid is None else fga_ids.namespace_object(uuid)

    async def trashed(self, kind: TrashKind, segments: list[str]) -> list[TrashRecord]:
        """The objects in the trash that were dropped under a name, oldest first, or only the one `?uuid=` names."""
        key = (kind, tuple(segments))
        if key not in self._trashed:
            canonical = fga_ids.canonical_object_id(segments)
            async with (await get_database(self._request)).reading() as session:
                records = await trash.named(session, canonical, kind=kind)
            self._trashed[key] = [record for record in records if self.wanted_uuid in (None, record.uuid)]
        return self._trashed[key]

    @property
    def wanted_uuid(self) -> str | None:
        """The request's `?uuid=`, if any."""
        return self._request.query_params.get("uuid")

    async def dropped_to_revoke_on(self, kind: str, segments: list[str]) -> list[TrashRecord]:
        """The objects in the trash that a revoke by name may mean.

        Empty when an object has the name now and the request gives no `?uuid=`, since the revoke then means that object.

        Raises:
            UnidentifiedObjectError: The object that has the name has no uuid.
        """
        if kind not in ("table", "namespace"):
            return []
        if self.wanted_uuid is None and await self.object(kind, segments) is not None:
            return []
        return await self.trashed("table" if kind == "table" else "namespace", segments)

    async def role_project(self, role_id: str) -> str | None:
        """The project of the role with this uuid, spelled exactly as in its grants, or `None` when there is no such role."""
        async with (await get_database(self._request)).reading() as session:
            return {str(role): project for role, project in (await roles.projects_of(session, [UUID(role_id)])).items()}.get(role_id)

    async def trashed_as_transaction(self, segments: list[str]) -> list[TrashRecord]:
        """The dropped table that the transaction id `<table id>$<uuid>` names, if any.

        A recoverable drop answers the table's uuid as its transaction id, and `DescribeTransaction` follows the deletion.
        """
        if len(segments) < 2:
            return []
        return [record for record in await self.trashed("table", segments[:-1]) if record.uuid == segments[-1]]

    def keep_answer(self, relation: str | None, obj: str, held: bool | None) -> None:  # noqa: FBT001 — the answer kept, not a switch
        """Keep for the endpoint whether the caller holds `relation` on `obj`, asked beside the one the router decided on.

        Keeps nothing where no second relation was asked, which is `None` for both.
        """
        if relation is not None and held is not None:
            self._answers[relation, obj] = held

    def answered(self, relation: str, obj: str) -> bool | None:
        """Whether the caller holds `relation` on `obj`; `None` when this request did not ask it beside another."""
        return self._answers.get((relation, obj))

    def admit_trashed(self, kind: TrashKind, segments: list[str], records: list[TrashRecord]) -> None:
        """Record which objects in the trash the caller was authorized to act on."""
        self._admitted[(kind, tuple(segments))] = records

    async def admitted_trash(self, kind: TrashKind, segments: list[str]) -> list[TrashRecord]:
        """The objects in the trash under a name that the caller may act on. All of them when OpenFGA is off.

        Raises:
            InternalError: OpenFGA is on and `admit_trashed` was not called for this name.
        """
        key = (kind, tuple(segments))
        if key in self._admitted:
            return self._admitted[key]
        if self._settings.fga_enabled:
            raise InternalError(f"no authorization decided which trashed {kind} under {fga_ids.canonical_object_id(segments)!r} this caller may act on")
        return await self.trashed(kind, segments)


#: Declared by each trash endpoint so that it is documented. `Resolver.trashed` reads the value.
TrashedUuidQuery = Annotated[
    str | None, Query(description="The uuid of the dropped object to act on, when several dropped objects held this name; the answer lists them.")
]


async def get_resolver(request: Request, settings: SettingsDep) -> Resolver:
    """This request's one `Resolver`. FastAPI caches it, so everything in the request shares it."""
    return Resolver(request, settings)


ResolverDep = Annotated[Resolver, Depends(get_resolver)]


async def get_resolved_table(request: Request, ns: NamespaceDep, resolver: ResolverDep) -> ResolvedTable:
    """The table that the request's `{id}` names, as it was resolved for the authorization."""
    return await resolver.table(parse_identifier(request.path_params["id"]), ns=ns)


ResolvedTableDep = Annotated[ResolvedTable, Depends(get_resolved_table)]


async def get_door_table(ns: NamespaceDep, settings: SettingsDep, resolved: ResolvedTableDep, *, database: DatabaseDep, request: Request) -> DoorTable:
    """The table that the request's `{id}` names, ready to be read or written."""
    return _door_table(ns, settings, resolved, database=database, request=request)


def _door_table(ns: LanceNamespace, settings: Settings, resolved: ResolvedTable, *, database: Database, request: Request) -> DoorTable:
    # The header is read off the request so that it does not become a documented parameter of every endpoint.
    return DoorTable(
        ns,
        table_claims.claims_of(settings, database),
        resolved,
        judge=declared_base_judge(settings, database),
        file_commit=door_commit_filer(settings, database),
        database=database,
        originator=originator_hint(request.headers.get("x-lance-originator")),
    )


def door_commit_filer(settings: Settings, database: Database) -> table_claims.CommitFiler | None:
    """What files each commit before it is made.

    `None` when the commit reconciler is off, since nothing would then read or remove what is filed.
    """
    return table_claims.commit_filer(database) if settings.commit_reconcile_period_seconds else None


DoorTableDep = Annotated[DoorTable, Depends(get_door_table)]


async def get_transaction_table(ns: NamespaceDep, settings: SettingsDep, resolver: ResolverDep, *, database: DatabaseDep, request: Request) -> DoorTable:
    """The table of the request's transaction id, `<table id>$<transaction>`.

    Raises:
        InvalidInputError: The id names no table.
    """
    resolved = await resolver.table(transaction_table(parse_identifier(request.path_params["id"])), ns=ns)
    return _door_table(ns, settings, resolved, database=database, request=request)


TransactionTableDep = Annotated[DoorTable, Depends(get_transaction_table)]


async def get_data_namespace(request: Request, settings: SettingsDep, ns: NamespaceDep) -> LanceNamespace:
    """The request's connection with the timeouts for moving rows.

    Use it for queries, inserts, merges and index builds. The time limit of the ordinary connection would cut off a long
    transfer. A connection the catalog did not build, such as a test's, is returned as it is.
    """
    twin = await run_in_threadpool(_connections(request).data_twin, settings, ns)
    return twin or ns


DataNamespaceDep = Annotated[LanceNamespace, Depends(get_data_namespace)]


async def get_fga_client(request: Request) -> OpenFgaClient | None:
    """The OpenFGA client, or `None` when authorization is off.

    Raises:
        InternalError: The startup did not set one.
    """
    return app_wire(request, "fga", OpenFgaClient, none_is_off=True)


FgaClientDep = Annotated[OpenFgaClient | None, Depends(get_fga_client)]


async def get_storage_options(settings: SettingsDep) -> StorageOptions:
    """The object store options for opening a dataset, with the timeouts for moving rows, which are fixed at the open."""
    return settings.storage_options(plane="data")


StorageOptionsDep = Annotated[StorageOptions, Depends(get_storage_options)]


#: Characters. Whoever consumes the events may use the value as a key.
_MAX_ORIGINATOR = 128


def originator_hint(raw: str | None) -> str | None:
    """The person named by the `x-lance-originator` header, or `None` when it does not name one.

    Security: the header is not verified. It only suggests whom to notify, and must never authorize anything. A role, a
    wildcard or a value that is too long is dropped and never repaired, because a repaired value could reach the wrong
    person.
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
    """The request's lineage emitter: the app's, adding the person a service writes for and the owner of a warehouse the request read."""
    return OriginatorBoundEmitter(
        inner=app_wire(request, "lineage_emitter", LineageEmitter), originator=originator_hint(x_lance_originator), owner_read=partial(_owner_read, request)
    )


LineageEmitterDep = Annotated[LineageEmitter, Depends(get_lineage_emitter)]


async def get_run(
    *,
    run_id: Annotated[str | None, Header(alias=run_context.RUN_ID_HEADER, description="The id of the run that writes, a UUID.")] = None,
    job_namespace: Annotated[
        str | None, Header(alias=run_context.JOB_NAMESPACE_HEADER, description="The namespace of the run's job. Required with a run id.")
    ] = None,
    job: Annotated[str | None, Header(alias=run_context.JOB_HEADER, description="The name of the run's job. Required with a run id.")] = None,
    inputs: Annotated[
        str | None,
        Header(
            alias=run_context.INPUTS_HEADER,
            description=f"The tables the run read, at most {run_context.MAX_INPUTS}: a JSON array of "
            '`{"table": [<id segment>, ...], "version": <n>, "branch": <name>}`. Leave out `branch` for the main branch.',
        ),
    ] = None,
) -> RunContext | None:
    """The run that the request's headers name, or `None`.

    Each header is a string here, so that `run_context` alone judges its value and words the refusal.
    """
    named = {
        run_context.RUN_ID_HEADER: run_id,
        run_context.JOB_NAMESPACE_HEADER: job_namespace,
        run_context.JOB_HEADER: job,
        run_context.INPUTS_HEADER: inputs,
    }
    return run_context.from_headers({name: value for name, value in named.items() if value is not None})


RunDep = Annotated[RunContext | None, Depends(get_run)]


#: How long a change waits for each name or uuid its event gives beside the object's id. On a store that never answers,
#: connecting to a warehouse takes 32 s to give up, and reading its index of names 10 s (pylance 15.0.0).
EVENT_LOOKUP_TIMEOUT_SECONDS: Final = 5.0


class ObjectUuids:
    """Looks up the uuids that events name tables and namespaces by.

    What cannot be read is `None`, because the change the event tells of must not fail for it.
    """

    def __init__(self, request: Request, settings: Settings, *, resolver: Resolver) -> None:
        self._request = request
        self._settings = settings
        self._resolver = resolver

    async def _connection(self, segments: list[str]) -> LanceNamespace | None:
        try:
            return await namespace_for_warehouse(self._request, self._settings, segments[0])
        except BaseException as exc:  # a Rust panic too: the event goes without the uuid
            if not is_fault(exc):
                raise
            log.info("event_uuids_unrouted", extra={"segments": segments, "error": str(exc)[:300]})
            return None

    async def table(self, segments: list[str], *, location: str | None = None, uuid: str | None = None) -> DatasetUuids:
        """A table's uuid and its namespace's. The table's is `uuid` if given, else that of `location`, else of the name."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return DatasetUuids(table_uuid=uuid)
        database = await get_database(self._request)
        table_uuid = uuid or await run_in_threadpool(partial(object_uuids.table_uuid, ns, database, segments, location=location))
        return DatasetUuids(table_uuid=table_uuid, namespace_uuid=await self._namespace_uuid(segments[:-1], ns=ns))

    async def _namespace_uuid(self, segments: list[str], *, ns: LanceNamespace) -> str | None:
        """The uuid of a namespace, or `None` for the root, a warehouse, one that is gone, or a failed read."""
        # One segment is a warehouse, which is identified by its id.
        if len(segments) < 2:
            return None
        try:
            properties = await self._resolver.namespace_properties(segments, ns=ns)
        except BaseException as exc:  # a Rust panic too: the event goes without the uuid
            if not is_fault(exc):
                raise
            log.info("event_namespace_uuid_unread", extra={"namespace": segments, "error": str(exc)[:300]})
            return None
        return uuid_of(properties)

    async def branch_identifier(self, segments: list[str], branch: str) -> str | None:
        """The identifier of a branch, which a branch made again under the name does not share. `None` when unread."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return None
        try:
            resolved = await run_in_threadpool(table_claims.resolve, ns, await get_database(self._request), segments)
        except BaseException as exc:  # a Rust panic too: the event goes without the identifier
            if not is_fault(exc):
                raise
            log.info("event_branch_identifier_unresolved", extra={"segments": segments, "error": str(exc)[:300]})
            return None
        if resolved.location is None:
            return None
        # `versions.branch_identifier` answers `None` on any failure.
        return await run_in_threadpool(versions.branch_identifier, resolved.location, self._settings.storage_options(plane="data"), segments, branch=branch)

    async def namespace(self, segments: list[str]) -> ControlUuids:
        """A namespace's uuid and its parent namespace's."""
        ns = await self._connection(segments) if segments else None
        if ns is None:
            return ControlUuids()
        return ControlUuids(object_uuid=await self._namespace_uuid(segments, ns=ns), namespace_uuid=await self._namespace_uuid(segments[:-1], ns=ns))

    async def namespace_of(self, name: str) -> str | None:
        """The uuid of the namespace that holds a table or namespace.

        `None` when a warehouse holds it, and when a read failed or took longer than `EVENT_LOOKUP_TIMEOUT_SECONDS`.
        """
        segments = [segment for segment in parse_identifier(name) if segment][:-1]
        try:
            async with asyncio.timeout(EVENT_LOOKUP_TIMEOUT_SECONDS):
                ns = await self._connection(segments) if segments else None
                return None if ns is None else await self._namespace_uuid(segments, ns=ns)
        except TimeoutError:
            log.info("event_namespace_uuid_unread", extra={"namespace": segments, "error": f"no answer in {EVENT_LOOKUP_TIMEOUT_SECONDS} s"})
            return None


async def get_object_uuids(request: Request, settings: SettingsDep, resolver: ResolverDep) -> ObjectUuids:
    """This request's `ObjectUuids`."""
    return ObjectUuids(request, settings, resolver=resolver)


ObjectUuidsDep = Annotated[ObjectUuids, Depends(get_object_uuids)]


class UuidNamingControlEmitter:
    """The app's control emitter, which fills in the uuids an event does not have.

    The namespace's uuid is looked up by name, so a request that drops or moves an object must read it before the change
    and set it on the event. The lookup reads the store, so call `named` before opening the transaction that calls `owe`:
    `owe` and `seal` fill in only what the event's own `object_id` says.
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
    """Whether `event` is about a table or namespace and gives its name."""
    kind = event.object_id.partition(":")[0]
    return kind in ("table", "namespace") and event.object_name is not None


def _with_own_uuid(event: CatalogControlEvent) -> CatalogControlEvent:
    """`event` with `object_uuid` taken from its `object_id`, when that holds a uuid."""
    key = event.object_id.partition(":")[2]
    if _names_by_name(event) and event.object_uuid is None and is_spelled_as_a_uuid(key):
        return event.model_copy(update={"object_uuid": key})
    return event


def control_emitter_of(request: Request, uuids: ObjectUuids) -> CatalogControl:
    """The app's control emitter, wrapped to fill in uuids."""
    return UuidNamingControlEmitter(app_wire(request, "control_emitter", CatalogControl), uuids)


async def get_control_emitter(request: Request, uuids: ObjectUuidsDep) -> CatalogControl:
    """This request's control emitter."""
    return control_emitter_of(request, uuids)


ControlEmitterDep = Annotated[CatalogControl, Depends(get_control_emitter)]


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def get_clock() -> Callable[[], datetime]:
    """The clock, in UTC, that deadlines are set from. A test overrides this function to move the time."""
    return _utc_now


ClockDep = Annotated[Callable[[], datetime], Depends(get_clock)]


async def get_vendor(request: Request) -> CredentialVendor:
    """The credential vendor. When vending is off it is one that gives out no credentials."""
    return app_wire(request, "vendor", CredentialVendor)


VendorDep = Annotated[CredentialVendor, Depends(get_vendor)]
