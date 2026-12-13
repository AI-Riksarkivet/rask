"""The recoverable drop and its undrop on the TABLE and NAMESPACE rungs (#75, #96).

With a grace period a drop detaches its object rather than destroying it, marks its row in the catalog's database dropped
for its undrop to act on, and keeps the owner's grants for that undrop; ``purge=true`` destroys at once and leaves no row.
A recoverable cascade never issues the destructive native call, since a row pointing at bytes that call deleted would
be a lie, and its undrop rebuilds the subtree parents first.

The rows are the real database's and the claims a LOCAL filesystem control root's; the native namespace is a recording
stand-in, so a test asserts which native calls a door made. The deletion protection these doors consult
is a row of the catalog's database, pinned over HTTP by `tests/integration/test_protection_guards_deletion_not_history_reclaim.py`.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from lance_namespace import (
    ConcurrentModificationError,
    CreateNamespaceResponse,
    DeregisterTableResponse,
    DescribeNamespaceResponse,
    DescribeTableResponse,
    DropNamespaceResponse,
    ListNamespacesResponse,
    ListTablesResponse,
    RegisterTableResponse,
    TableNotFoundError,
)
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.dependencies import Resolver
from catalog.api.idempotency import KeyedDoor
from catalog.core.config import Settings
from catalog.services.owed_control import NoControl
from catalog.services.table_claims import ResolvedTable
from lakehouse.database import Database
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import app_holding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase
from tests.unit.named_resolver import door_resolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


#: The root the stand-in backend lays its tables out under (:func:`_location`).
#: A local root nothing is stored at: a destroy finds no byte to delete, and no store is reached.
_ROOT = "/nonexistent/bkt"


def _resolver(settings: Settings, ns: Any, monkeypatch: pytest.MonkeyPatch, *, database: Database | None = None) -> Resolver:
    """The catalog's own request resolver, routing every name to the stand-in backend ``ns``, as the lifespan's estate
    connection would; a request routed by a warehouse's row reads it from ``database``."""
    from starlette.requests import Request

    from catalog.api import dependencies

    async def _estate(*_a: Any, **_k: Any) -> Any:
        return ns

    monkeypatch.setattr(dependencies, "estate_namespace", _estate)
    scope: dict[str, Any] = {"type": "http", "query_string": b"", "headers": []}
    return Resolver(Request(scope if database is None else {**scope, "app": app_holding(database=database)}), settings)


def _settings(tmp_path: Any, *, grace_days: int = 0) -> Settings:
    """``grace_days=0`` is also the SHIPPED default (#75): recoverable drops are opt-in, because a
    grace period changes what `drop_table` means for every existing caller. The trash tests below
    pass it explicitly, which is exactly how a deployment turns the feature on."""
    return catalog_settings(trash_grace_days=grace_days, control_root=f"file://{tmp_path}", s3_endpoint_url="http://localhost:9")


def _uuid(canonical: str) -> str:
    """The uuid the catalog minted for the object named ``canonical`` (ADR 0173 §2).

    Derived from the name only so a stand-in backend can answer it without a store; every record is keyed by it, never
    by the name.
    """
    return str(uuid5(NAMESPACE_URL, canonical))


def _location(segments: list[str]) -> str:
    return f"{_ROOT}/{'_'.join(segments)}.lance"


def _stand(database_url: str, *tables: str) -> None:
    """Each table's row holding its location under its uuid, as the door that made the table left it."""
    for canonical in tables:
        seeding.put_table(database_url, _uuid(canonical), name=canonical, location=_location(canonical.split("$")))


class _RecordingNamespace:
    """Records the native calls a door makes.

    It describes a namespace with the ``rask.uuid`` property and a table at its location, as the real backend answers
    for objects the catalog's doors made.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []

    def describe_table(self, request: Any) -> Any:
        return DescribeTableResponse(location=_location(request.id), is_only_declared=False)

    def describe_namespace(self, request: Any) -> Any:
        return DescribeNamespaceResponse(properties={UUID_PROPERTY: _uuid("$".join(request.id))})

    def deregister_table(self, request: Any) -> Any:
        self.calls.append("deregister_table")
        return DeregisterTableResponse(id=request.id, location=_location(request.id))

    def drop_namespace(self, request: Any) -> Any:
        self.calls.append("drop_namespace")
        return DropNamespaceResponse()

    def list_namespaces(self, request: Any) -> Any:
        return ListNamespacesResponse(namespaces=[])

    def list_tables(self, request: Any) -> Any:
        tables = ["pages"] if request.id == ["bronze"] else []
        return ListTablesResponse(tables=tables)


# ---------------------------------------------------------------- the doors (shipped handlers)


def _resolved(database_url: str) -> ResolvedTable:
    """The table the door's name resolved to, as the router's resolution hands it to the handler."""
    _stand(database_url, "bronze$pages")
    location = _location(["bronze", "pages"])
    return ResolvedTable(segments=["bronze", "pages"], location=location, claim=seeding.table_at(database_url, location))


def _with_database[T](door: Callable[[Database], Awaitable[T]]) -> T:
    """Run ``door`` as its route runs it: on an event loop of its own, the catalog's database open around it."""

    async def _ran() -> T:
        async with opened_catalog_database() as database:
            return await door(database)

    return asyncio.run(_ran())


def _drop_table(settings: Settings, ns: Any, database_url: str) -> Any:
    from catalog.api.v1.endpoints import tables as t_ep

    async def _dropped() -> Any:  # noqa: ANN401 — the door's own answer
        async with opened_catalog_database() as database:
            return await t_ep.drop_table(
                context=AuthzContext(client=None, settings=settings, token=None),
                database=database,
                id="bronze$pages",
                keyed=KeyedDoor(scope="anonymous", key=None),
                ns=ns,  # structural stand-in, recorded not mocked
                table=_resolved(database_url),
                announcer=unfiled(NoControl()),
                so=StorageOptions(),
                uuids=NO_OBJECT_UUIDS,
            )

    return asyncio.run(_dropped())


# ---------------------------------------------------------------- #75 trash / undrop


class _TrashableNamespace(_RecordingNamespace):
    """Adds the describe/deregister/register trio the #75 drop→undrop path drives."""

    def describe_table(self, request: Any) -> Any:
        self.calls.append("describe_table")
        return super().describe_table(request)

    def register_table(self, request: Any) -> Any:
        self.calls.append(f"register_table:{request.location}")
        return RegisterTableResponse(location=request.location)


def test_undrop_without_a_record_is_an_honest_404(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired or never-trashed drop is genuinely unrecoverable — say so, rather than a 200 that
    recovers nothing."""
    from catalog.api.v1.endpoints import tables as t_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _TrashableNamespace()
    with pytest.raises(TableNotFoundError, match="no recoverable drop"):
        _with_database(
            lambda database: t_ep.undrop_table(
                database=database,
                id="bronze$gone",
                keyed=KeyedDoor(scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoControl()),
                uuids=NO_OBJECT_UUIDS,
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )
        )


def test_a_recoverable_drop_keeps_the_owner_grants(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    """Found by driving the DEPLOYED catalog, not by a unit test (these run FGA off): the drop revoked
    the table's tuples unconditionally, so after a recoverable drop the one person who needed to undrop
    it — its owner — was denied. A recoverable drop leaves an object that still exists; its grants die
    with the BYTES (at purge, or when expiry reclaims it), not with the pointer."""
    from unittest.mock import AsyncMock

    from catalog.api.authz import object_grants

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _TrashableNamespace()
    revoked = AsyncMock()
    original = object_grants.revoke_ownership
    object_grants.revoke_ownership = revoked
    try:
        _drop_table(settings, ns, catalog_database.url)
    finally:
        object_grants.revoke_ownership = original
    revoked.assert_not_awaited()


# ---------------------------------------------------------------- #96 the recoverable cascade


class _CascadableNamespace(_TrashableNamespace):
    """A two-level subtree — bronze → [pages, inner → [t2]] — enough shape to prove ordering.

    Every mutating call is recorded WITH its id (and drop_namespace with its behavior), because the
    defect under test is precisely WHICH native calls a cascade makes: the destructive one destroys
    children inside one `drop_namespace(cascade)`, the recoverable one must never issue it.
    """

    #: Tables listed in ``bronze`` whose location no row holds, so no uuid identifies them.
    unidentified: tuple[str, ...] = ()

    def list_tables(self, request: Any) -> Any:
        tables = {("bronze",): ["pages", *self.unidentified], ("bronze", "inner"): ["t2"]}.get(tuple(request.id), [])
        return ListTablesResponse(tables=tables)

    def list_namespaces(self, request: Any) -> Any:
        children = ["inner"] if request.id == ["bronze"] else []
        return ListNamespacesResponse(namespaces=children)

    def describe_table(self, request: Any) -> Any:
        self.calls.append(f"describe_table:{'$'.join(request.id)}")
        return _RecordingNamespace.describe_table(self, request)

    def deregister_table(self, request: Any) -> Any:
        self.calls.append(f"deregister_table:{'$'.join(request.id)}")
        return DeregisterTableResponse(id=request.id, location=_location(request.id))

    def drop_namespace(self, request: Any) -> Any:
        self.calls.append(f"drop_namespace:{'$'.join(request.id)}:{(request.behavior or 'restrict').lower()}")
        return DropNamespaceResponse()

    def create_namespace(self, request: Any) -> Any:
        self.calls.append(f"create_namespace:{'$'.join(request.id)}:{(request.mode or 'create').lower()}")
        return CreateNamespaceResponse()


def _drop_namespace_cascade(settings: Settings, ns: Any, database_url: str, *, purge: bool = False) -> Any:
    from lance_namespace import DropNamespaceRequest

    from catalog.api.v1.endpoints import namespaces as n_ep

    _stand(database_url, "bronze$pages", "bronze$inner$t2")
    return _with_database(
        lambda database: n_ep.drop_namespace(
            database=database,
            context=AuthzContext(client=None, settings=settings, token=None),
            id="bronze",
            keyed=KeyedDoor(scope="anonymous", key=None),
            ns=ns,
            resolver=door_resolver(settings),
            announcer=unfiled(NoControl()),
            body=DropNamespaceRequest(behavior="Cascade"),
            purge=purge,
            uuids=NO_OBJECT_UUIDS,
        )
    )


def test_a_recoverable_cascade_detaches_the_subtree_and_files_a_record_per_child(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    """#96's whole content. A trash record pointing at bytes the native cascade deleted would be a
    lie, so with a grace period the cascade must never issue the destructive native call: tables are
    DEREGISTERED (bytes stay), namespaces emptied then dropped plainly, and every destroyed object —
    both tables, both namespaces — has a trash record undrop can act on. A table no row identifies (ADR 0230 §13) has no
    row to mark: it is detached after the mark, as the estate admin's deregister detaches one, and kept by no record."""
    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    ns.unidentified = ("ghost",)
    _drop_namespace_cascade(settings, ns, catalog_database.url)

    assert not any(c.endswith(":cascade") for c in ns.calls), "the destructive native cascade ran despite a grace period"
    assert "deregister_table:bronze$pages" in ns.calls
    assert "deregister_table:bronze$inner$t2" in ns.calls
    # Namespaces fall deepest-first, and only after every table is detached — each drop hits an
    # already-empty namespace (restrict semantics hold without relying on them).
    drops = [c for c in ns.calls if c.startswith("drop_namespace:")]
    assert drops == ["drop_namespace:bronze$inner:restrict", "drop_namespace:bronze:restrict"]
    assert ns.calls.index("deregister_table:bronze$inner$t2") < ns.calls.index(drops[0])
    assert ns.calls.index("deregister_table:bronze$pages") < ns.calls.index("deregister_table:bronze$ghost") < ns.calls.index(drops[0])

    filed = {(row["kind"], row["dropped_as"]): row for row in seeding.trashed(catalog_database.url)}
    assert sorted(filed) == [("namespace", "bronze"), ("namespace", "bronze$inner"), ("table", "bronze$inner$t2"), ("table", "bronze$pages")]
    assert filed[("table", "bronze$pages")]["location"] == _location(["bronze", "pages"])
    # Each row is its object's, names the cascade that dropped it by the dropped namespace's uuid, and owes no step.
    assert {key: (str(row["object_uuid"]), str(row["cascade"]), row["owed_step"]) for key, row in filed.items()} == {
        (kind, name): (_uuid(name), _uuid("bronze"), None) for kind, name in filed
    }


def test_a_recoverable_cascade_its_mark_refuses_detaches_nothing(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    """The mark is the cascade's whole judgement, so a cascade it refuses changes nothing: a table no row identifies is
    detached only once the subtree is marked. Here a listed table's row owes a step another request holds."""
    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    ns.unidentified = ("ghost",)
    _stand(catalog_database.url, "bronze$pages", "bronze$inner$t2")
    seeding.owe_table_step(catalog_database.url, _uuid("bronze$pages"), step="rename", by=uuid4().hex)

    with pytest.raises(ConcurrentModificationError):
        _drop_namespace_cascade(settings, ns, catalog_database.url)

    assert [call for call in ns.calls if call.startswith(("deregister_table:", "drop_namespace:"))] == []
    assert seeding.trashed(catalog_database.url) == []


def test_a_purging_cascade_removes_bottom_up_and_a_table_holding_no_data_leaves_no_trash_record(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    """The explicit opt-out, same word as the table door: purge means destroy with no undrop. These tables hold no
    dataset, so nothing waits for the purge and no trash record is left.

    It destroys BOTTOM-UP rather than forwarding `behavior=Cascade`: the `dir` backend the chart runs
    does not implement the native cascade at all (#117). What a destroy leaves to its trash task is pinned over moto
    (`tests/integration/test_moto_s3.py::test_a_destructive_drop_deletes_no_dataset_in_the_request_and_its_trash_task_leaves_no_byte`).
    """
    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns, catalog_database.url, purge=True)
    assert "drop_namespace:bronze:restrict" in ns.calls  # the root, once every child is gone
    assert not any(c.endswith(":cascade") for c in ns.calls)
    # Each table's row goes by deregister, and a residue record lives only while bytes wait for the purge ([[LH-532]]).
    assert seeding.trashed(catalog_database.url) == [], "a destructive cascade left a trash record behind it"


def test_namespace_undrop_rebuilds_the_whole_subtree(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """The plural undrop: namespaces shallowest-first, then every table re-registered at its old id
    from the RELATIVE location form (#75's dir-backend lesson), and the records cleared. It restores what its own
    cascade dropped: a row an earlier cascade of the same namespace left in the trash is not gathered into it."""
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns, catalog_database.url)
    ns.calls.clear()
    root = next(row for row in seeding.trashed(catalog_database.url) if row["dropped_as"] == "bronze")
    earlier = str(uuid4())
    seeding.put_trash(
        catalog_database.url, earlier, name="bronze$earlier", cascade=root["cascade"], drop_id="an-earlier-cascade", location="bronze_earlier.lance"
    )

    async def _undropped() -> None:
        async with opened_catalog_database() as database:
            await n_ep.undrop_namespace(
                database=database,
                id="bronze",
                keyed=KeyedDoor(scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoControl()),
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )

    asyncio.run(_undropped())

    creates = [c for c in ns.calls if c.startswith("create_namespace:")]
    assert creates == ["create_namespace:bronze:create", "create_namespace:bronze$inner:create"], "parents must exist before children"
    assert "register_table:bronze_pages.lance" in ns.calls
    assert "register_table:bronze_inner_t2.lance" in ns.calls
    assert ns.calls.index(creates[1]) < ns.calls.index("register_table:bronze_inner_t2.lance")
    assert "register_table:bronze_earlier.lance" not in ns.calls
    assert [row["object_uuid"] for row in seeding.trashed(catalog_database.url)] == [UUID(earlier)], "a recovered record must be cleared"


def test_namespace_undrop_without_a_record_is_an_honest_404(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from lance_namespace import NamespaceNotFoundError

    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()  # structural stand-in, same as every door test here
    with pytest.raises(NamespaceNotFoundError, match="no recoverable drop"):
        _with_database(
            lambda database: n_ep.undrop_namespace(
                database=database,
                id="bronze",
                keyed=KeyedDoor(scope="anonymous", key=None),
                ns=ns,
                root=_ROOT,
                settings=settings,
                token=None,
                announcer=unfiled(NoControl()),
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )
        )


def test_namespace_tasks_reports_the_pending_expiry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """The deadline the owner is racing must be visible on the namespace rung too, with the uuid an undrop names it by."""
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()

    def _tasks() -> Any:  # noqa: ANN401 — the door's own answer
        return _with_database(lambda database: n_ep.namespace_tasks(id="bronze", resolver=_resolver(settings, ns, monkeypatch, database=database)))

    assert _tasks() == []
    _drop_namespace_cascade(settings, ns, catalog_database.url)
    entries = _tasks()
    assert [entry.uuid for entry in entries] == [_uuid("bronze")] and entries[0].expires_at, "the undrop deadline is invisible"
