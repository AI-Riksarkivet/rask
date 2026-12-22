"""The recoverable drop of a table or a namespace, and its undrop.

With a grace period a drop detaches the object and marks its row dropped; `purge=true` destroys at once. The native
namespace is a recording stand-in, because which native calls a door makes decides whether the bytes survive.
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
from lakehouse.database import Database
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.app_state import app_holding
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase
from tests.unit.named_resolver import door_resolver
from tests.unit.no_uuids import NO_OBJECT_UUIDS


#: The root the stand-in backend lays its tables out under. Nothing is stored there, so a destroy finds no byte to delete.
_ROOT = "/nonexistent/bkt"


def _resolver(settings: Settings, ns: Any, monkeypatch: pytest.MonkeyPatch, *, database: Database | None = None) -> Resolver:
    """The catalog's own resolver, routing every name to the stand-in `ns`. A warehouse's row is read from `database`."""
    from starlette.requests import Request

    from catalog.api import dependencies

    async def _estate(*_a: Any, **_k: Any) -> Any:
        return ns

    monkeypatch.setattr(dependencies, "estate_namespace", _estate)
    monkeypatch.setattr(dependencies, "namespace_for_root", _estate)
    scope: dict[str, Any] = {"type": "http", "query_string": b"", "headers": []}
    return Resolver(Request(scope if database is None else {**scope, "app": app_holding(database=database)}), settings)


def _settings(tmp_path: Any, *, grace_days: int = 0) -> Settings:
    """The catalog's settings. With `grace_days=0`, also the shipped default, a drop destroys at once."""
    return catalog_settings(trash_grace_days=grace_days, control_root=f"file://{tmp_path}", s3_endpoint_url="http://localhost:9")


def _uuid(canonical: str) -> str:
    """The uuid of the object named `canonical`, derived from the name so that the stand-in backend needs no store."""
    return str(uuid5(NAMESPACE_URL, canonical))


def _location(segments: list[str]) -> str:
    return f"{_ROOT}/{'_'.join(segments)}.lance"


def _stand(database_url: str, *tables: str) -> None:
    """Each table's row holding its location under its uuid, as the door that made the table left it."""
    for canonical in tables:
        seeding.put_table(database_url, _uuid(canonical), name=canonical, location=_location(canonical.split("$")))


class _RecordingNamespace:
    """Records the native calls a door makes, and describes objects as the real backend does."""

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


def _with_database[T](door: Callable[[Database], Awaitable[T]]) -> T:
    """Run `door` on an event loop of its own, with the catalog's database open around it."""

    async def _ran() -> T:
        async with opened_catalog_database() as database:
            return await door(database)

    return asyncio.run(_ran())


class _TrashableNamespace(_RecordingNamespace):
    """Adds the describe, deregister and register calls a drop and its undrop make."""

    def describe_table(self, request: Any) -> Any:
        self.calls.append("describe_table")
        return super().describe_table(request)

    def register_table(self, request: Any) -> Any:
        self.calls.append(f"register_table:{request.location}")
        return RegisterTableResponse(location=request.location)


def test_undrop_without_a_record_is_an_honest_404(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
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
                context=AuthzContext(client=None, settings=settings, token=None),
                announcer=unfiled(NoControl()),
                uuids=NO_OBJECT_UUIDS,
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )
        )


class _CascadableNamespace(_TrashableNamespace):
    """The namespace `bronze` holding the table `pages` and the namespace `inner`, which holds the table `t2`.

    Every changing call is recorded with its id, and `drop_namespace` with its behavior too, since a native cascade
    destroys the children.
    """

    #: Tables listed in `bronze` whose location no row holds, so no uuid identifies them.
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
    """The native cascade deletes the tables' bytes, and an undrop would have nothing to restore. So each table is
    deregistered, and each namespace dropped once it is empty. A table no row identifies is detached and leaves no record."""
    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    ns.unidentified = ("ghost",)
    _drop_namespace_cascade(settings, ns, catalog_database.url)

    assert not any(c.endswith(":cascade") for c in ns.calls), "the destructive native cascade ran despite a grace period"
    assert "deregister_table:bronze$pages" in ns.calls
    assert "deregister_table:bronze$inner$t2" in ns.calls
    # Namespaces go deepest first, and only after every table is detached, so each is empty when it is dropped.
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
    """The subtree is marked dropped before anything is detached. The mark is refused here because a listed table's row owes
    a step another request holds."""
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
    """The door walks the subtree itself, because Lance's `dir` backend does not implement the native cascade."""
    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()
    _drop_namespace_cascade(settings, ns, catalog_database.url, purge=True)
    assert "drop_namespace:bronze:restrict" in ns.calls  # the root, once every child is gone
    assert not any(c.endswith(":cascade") for c in ns.calls)
    # A trash record outlives a purge only while bytes wait to be deleted, and these tables hold none.
    assert seeding.trashed(catalog_database.url) == [], "a destructive cascade left a trash record behind it"


def test_namespace_undrop_rebuilds_the_whole_subtree(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """Namespaces come back parents first, then every table, registered by a location relative to the root, the form the
    `dir` backend takes. A table an earlier cascade of the same namespace dropped stays in the trash."""
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    seeding.put_warehouse(catalog_database.url, {"id": "bronze", "project": "acme"})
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
                context=AuthzContext(client=None, settings=settings, token=None),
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
                context=AuthzContext(client=None, settings=settings, token=None),
                announcer=unfiled(NoControl()),
                resolver=_resolver(settings, ns, monkeypatch, database=database),
            )
        )


def test_namespace_tasks_reports_the_pending_expiry(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """An owner needs the deadline, and the uuid an undrop names the object by."""
    from catalog.api.v1.endpoints import namespaces as n_ep

    settings = _settings(tmp_path, grace_days=7)
    ns: Any = _CascadableNamespace()

    def _tasks() -> Any:  # noqa: ANN401 — the door's own answer
        return _with_database(lambda database: n_ep.list_namespace_tasks(id="bronze", resolver=_resolver(settings, ns, monkeypatch, database=database)))

    assert _tasks() == []
    _drop_namespace_cascade(settings, ns, catalog_database.url)
    entries = _tasks()
    assert [entry.uuid for entry in entries] == [_uuid("bronze")] and entries[0].expires_at, "the undrop deadline is invisible"
