"""`DELETE /management/v1/warehouses/{id}`, with authorization off.

The warehouse is a row of the test's own database. Its namespace connection is a double that records drops, so no test
reaches S3.
"""

import asyncio
from contextlib import nullcontext
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi import Request
from lance_namespace import (
    DescribeNamespaceRequest,
    DescribeNamespaceResponse,
    InvalidInputError,
    ListNamespacesRequest,
    ListNamespacesResponse,
    ListTablesRequest,
    ListTablesResponse,
    NamespaceNotEmptyError,
    NamespaceNotFoundError,
)
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.hierarchy import ContainerHoldsError
from catalog.api.idempotency import KeyedDoor
from catalog.core.config import Settings
from catalog.core.not_found import WarehouseNotFoundError
from catalog.services import warehouses
from catalog.services.owed_control import NoControl
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.app_state import request_on
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings
from tests.postgres_server import PostgresDatabase
from tests.unit.no_uuids import NO_OBJECT_UUIDS


@pytest.fixture(autouse=True)
def _the_bucket_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    """The delete asks the store whether the bucket exists, and there is no store here."""
    monkeypatch.setattr(warehouses, "bucket_is_missing", lambda _bucket, _storage_options: False)


def _settings(tmp_path: Any) -> Settings:
    return catalog_settings(control_root=f"file://{tmp_path}")


class _FakeNamespace:
    """The warehouse's namespace connection.

    `held` names the empty namespaces directly in the warehouse. A name whose first segment is in `missing` is not found,
    as after a delete that stopped once it had dropped the warehouse's own namespace.
    """

    def __init__(self, *, held: tuple[str, ...] = (), missing: frozenset[str] = frozenset()) -> None:
        self.dropped: list[list[str]] = []
        self._held = held
        self._missing = missing

    def _require(self, segments: list[str] | None) -> None:
        if segments and segments[0] in self._missing:
            raise NamespaceNotFoundError(f"namespace not found: {segments}")

    def describe_namespace(self, request: DescribeNamespaceRequest) -> DescribeNamespaceResponse:
        """Answers with a uuid, as the backend does."""
        self._require(request.id)
        return DescribeNamespaceResponse(properties={UUID_PROPERTY: str(uuid5(NAMESPACE_URL, "$".join(request.id or [])))})

    def list_tables(self, request: ListTablesRequest) -> ListTablesResponse:
        self._require(request.id)
        return ListTablesResponse(tables=[])

    def list_namespaces(self, request: ListNamespacesRequest) -> ListNamespacesResponse:
        self._require(request.id)
        return ListNamespacesResponse(namespaces=list(self._held) if len(request.id or []) == 1 else [])

    def drop_namespace(self, request: Any) -> None:
        self._require(request.id)
        self.dropped.append(list(request.id))


class _Connections:
    """The catalog's connections, answering the double for the warehouse's root."""

    def __init__(self, root_uri: str, ns: _FakeNamespace) -> None:
        self._root_uri = root_uri
        self._ns = ns

    def connection(
        self, _settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: str = "metadata", renewed: bool = False
    ) -> _FakeNamespace:
        assert (root, endpoint) == (self._root_uri, None), f"the delete reached {root!r} at {endpoint!r}, not its warehouse's root"
        return self._ns


def _request(root_uri: str = "s3://acme-bkt", ns: _FakeNamespace | None = None) -> Request:
    """A request with the app state the delete reads."""
    return request_on(connections=_Connections(root_uri, ns if ns is not None else _FakeNamespace()))


def _seed(database_url: str, *, protected: bool = False) -> None:
    """Put project acme's warehouse `acme-wh`, on bucket `acme-bkt`, in the catalog's database."""
    seeding.put_warehouse(database_url, {"id": "acme-wh", "bucket": "acme-bkt", "project": "acme", "protected": protected})


def _stands(database_url: str, warehouse_id: str = "acme-wh") -> bool:
    """Whether the warehouse is there and no delete of it has finished."""
    row = seeding.read_warehouse(database_url, warehouse_id)
    return row is not None and row.deleted_at is None


def _delete(
    settings: Settings,
    request: Any,
    *,
    warehouse_id: str = "acme-wh",
    cascade: bool = False,
    purge_bucket: bool = False,
    force: bool = False,
) -> Any:
    from catalog.api.v1.endpoints import warehouses as wh_ep

    async def _deleted() -> Any:
        async with opened_catalog_database() as database:
            return await wh_ep.delete_warehouse(
                context=AuthzContext(client=None, settings=settings, token=None),
                database=database,
                warehouse_id=warehouse_id,
                keyed=KeyedDoor(scope="anonymous", key=None),
                request=request,
                announcer=unfiled(NoControl()),
                uuids=NO_OBJECT_UUIDS,
                cascade=cascade,
                purge_bucket=purge_bucket,
                force=force,
            )

    return asyncio.run(_deleted())


def test_deleting_a_warehouse_the_registry_never_heard_of_is_a_404(tmp_path: Any) -> None:
    with pytest.raises(WarehouseNotFoundError):
        _delete(_settings(tmp_path), _request(), warehouse_id="ghost-wh")


def test_a_warehouse_that_still_holds_namespaces_refuses_and_names_every_one_of_them(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    ns = _FakeNamespace(held=("bronze", "silver"))
    with pytest.raises(NamespaceNotEmptyError) as exc:
        _delete(settings, _request(ns=ns))
    message = str(exc.value)
    assert "acme-wh$bronze" in message and "acme-wh$silver" in message
    assert "cascade=true" in message
    # The names are also a field of the problem body, so no client has to parse the sentence.
    assert isinstance(exc.value, ContainerHoldsError)
    assert exc.value.extensions == {"holds": ["acme-wh$bronze", "acme-wh$silver"]}
    assert _stands(catalog_database.url)
    assert ns.dropped == []


def test_a_delete_survives_a_warehouse_whose_own_row_is_already_gone(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    # An earlier delete stopped after dropping the warehouse's namespace. Refused here, nobody could delete the warehouse.
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    ns = _FakeNamespace(missing=frozenset({"acme-wh"}))
    result = _delete(settings, _request(ns=ns), cascade=True)
    assert ns.dropped == []
    assert result.namespaces_dropped == []
    assert not _stands(catalog_database.url)


def test_a_purge_refuses_a_bucket_that_is_reserved_platform_storage(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """A bucket can be reserved after a warehouse on it was made, so the delete asks again.

    Purging a reserved bucket would delete the estate's own storage.
    """
    settings = _settings(tmp_path)
    monkeypatch.setattr(type(settings), "reserved_bucket_set", property(lambda _self: frozenset({"acme-bkt"})))
    _seed(catalog_database.url)
    purged: list[str] = []
    monkeypatch.setattr(warehouses, "purge_bucket", lambda bucket, so, *, before_each_delete: purged.append(bucket) or 0)

    with pytest.raises(InvalidInputError) as exc:
        _delete(settings, _request(), purge_bucket=True)

    assert "reserved platform storage" in str(exc.value)
    assert purged == []
    assert _stands(catalog_database.url)


def test_force_true_overrides_the_protection_flag(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    settings = _settings(tmp_path)
    _seed(catalog_database.url, protected=True)
    _delete(settings, _request(), force=True)
    assert not _stands(catalog_database.url)


@pytest.mark.parametrize(
    ("force", "refused", "dropped"),
    [
        pytest.param(False, True, [], id="refused"),
        pytest.param(True, False, [["acme-wh", "bronze"], ["acme-wh", "silver"], ["acme-wh"]], id="forced"),
    ],
)
def test_a_cascade_over_a_protected_namespace_removes_nothing_unless_forced(
    tmp_path: Any, catalog_database: PostgresDatabase, force: bool, refused: bool, dropped: list[list[str]]
) -> None:
    """The protection of everything the cascade would remove is checked before anything is removed."""
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    seeding.put_protection(catalog_database.url, str(uuid5(NAMESPACE_URL, "acme-wh$bronze")), kind="namespace", armed_by="dex~alice")
    ns = _FakeNamespace(held=("bronze", "silver"))

    with pytest.raises(NamespaceNotEmptyError, match=r"namespace 'acme-wh\$bronze' is protected against deletion") if refused else nullcontext():
        _delete(settings, _request(ns=ns), cascade=True, force=force)

    assert (ns.dropped, _stands(catalog_database.url)) == (dropped, refused)
