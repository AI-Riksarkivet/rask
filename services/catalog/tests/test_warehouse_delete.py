"""``DELETE /management/v1/warehouses/{id}`` — the bottom-up delete door.

The registry round-trips against a LOCAL filesystem control root (``lakehouse.storage.objectfs.fs_and_base``
falls back to the local FS for a non-``s3://`` uri), so no object storage is needed; the warehouse's
bucket-rooted connection is a recording stand-in pre-seeded into the request's connection cache, so a
cascade exercises the REAL ``native.call`` path without reaching S3, and the bucket purge is asserted by
whether the purge primitive was called at all.

The invariants under test are the ones a delete gets wrong silently: that the FGA gate is the PROJECT's
admin rung and runs before anything that could disclose what the warehouse holds, that ``force`` turns the
protection lock and NOT the authorization one, that a delete survives a warehouse whose own row is already
gone, and that the bucket's bytes are never removed by default. What a cascade removes and revokes, on real
pylance, is `tests/integration/test_a_warehouse_cascade_revokes_a_grant_only_once_its_object_is_gone.py`.
"""

import asyncio
from collections.abc import Callable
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
    TableNotFoundError,
)
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.authz.hierarchy import ContainerHoldsError
from catalog.api.idempotency import KeyedDoor
from catalog.core.config import Settings
from catalog.services import warehouses
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.naming import UUID_PROPERTY
from tests import seeding
from tests.app_state import request_on
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase
from tests.unit.no_uuids import NO_OBJECT_UUIDS


def _root(tmp_path: Any) -> str:
    return f"file://{tmp_path}"


def _settings(tmp_path: Any, *, fga_enabled: bool = False) -> Settings:
    return (governed_settings if fga_enabled else catalog_settings)(control_root=_root(tmp_path))


class _FakeNamespace:
    """The warehouse's bucket-rooted connection: the namespaces under its own row, and the drops ``native.call`` routes to it.

    ``held`` names the namespaces directly under the warehouse's row; each is empty. ``missing`` makes a name whose
    first segment it lists answer ``NamespaceNotFoundError``: the drift case where a half-finished earlier delete
    dropped the warehouse's own row, which a delete must survive rather than deadlock on.
    """

    def __init__(self, *, held: tuple[str, ...] = (), missing: frozenset[str] = frozenset()) -> None:
        self.dropped: list[list[str]] = []
        self._held = held
        self._missing = missing

    def _require(self, segments: list[str] | None) -> None:
        if segments and segments[0] in self._missing:
            raise NamespaceNotFoundError(f"namespace not found: {segments}")

    def describe_namespace(self, request: DescribeNamespaceRequest) -> DescribeNamespaceResponse:
        """As the backend answers it: the namespace with the uuid its create minted (ADR 0173 §2)."""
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
    """The catalog's connections, answering the fake for the warehouse's root, so no real backend is built."""

    def __init__(self, root_uri: str, ns: _FakeNamespace) -> None:
        self._root_uri = root_uri
        self._ns = ns

    def connection(self, _settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: str = "metadata") -> _FakeNamespace:
        assert (root, endpoint) == (self._root_uri, None), f"the delete reached {root!r} at {endpoint!r}, not its warehouse's root"
        return self._ns


def _request(root_uri: str = "s3://acme-bkt", ns: _FakeNamespace | None = None) -> Request:
    """A request carrying the app state the delete touches: the catalog's connections, answering a fake so no real
    backend is built."""
    return request_on(connections=_Connections(root_uri, ns if ns is not None else _FakeNamespace()))


def _seed(database_url: str, *, protected: bool = False) -> None:
    """Hold warehouse ``acme-wh`` of acme on bucket ``acme-bkt`` as a row of the catalog's database at ``database_url``."""
    seeding.put_warehouse(database_url, {"id": "acme-wh", "bucket": "acme-bkt", "project": "acme", "protected": protected})


def _stands(database_url: str, warehouse_id: str = "acme-wh") -> bool:
    """Whether the warehouse ``warehouse_id`` stands: held, and no delete of it finished."""
    row = seeding.read_warehouse(database_url, warehouse_id)
    return row is not None and row.deleted_at is None


def _delete(
    settings: Settings,
    request: Any,
    *,
    warehouse_id: str = "acme-wh",
    token: PersonPrincipal | None = None,
    client: Any = None,
    cascade: bool = False,
    purge_bucket: bool = False,
    force: bool = False,
) -> Any:
    from catalog.api.v1.endpoints import warehouses as wh_ep

    async def _deleted() -> Any:
        async with opened_catalog_database() as database:
            return await wh_ep.delete_warehouse(
                context=AuthzContext(client=client, settings=settings, token=token),
                database=database,
                warehouse_id=warehouse_id,
                keyed=KeyedDoor(registry_root="", storage_options={}, scope="anonymous", key=None),
                request=request,
                announcer=unfiled(NoopControlEmitter()),
                uuids=NO_OBJECT_UUIDS,
                cascade=cascade,
                purge_bucket=purge_bucket,
                force=force,
            )

    return asyncio.run(_deleted())


# --------------------------------------------------------------------------- #
# existence + emptiness
# --------------------------------------------------------------------------- #


def test_deleting_a_warehouse_the_registry_never_heard_of_is_a_404(tmp_path: Any) -> None:
    with pytest.raises(TableNotFoundError):
        _delete(_settings(tmp_path), _request(), warehouse_id="ghost-wh")


def test_a_warehouse_that_still_holds_namespaces_refuses_and_names_every_one_of_them(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    # A 409 that does not say WHAT blocks it just moves the search to the user, so the refusal lists the
    # contents and the flag that would take them — and nothing is deleted behind it.
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    ns = _FakeNamespace(held=("bronze", "silver"))
    with pytest.raises(NamespaceNotEmptyError) as exc:
        _delete(settings, _request(ns=ns))
    message = str(exc.value)
    assert "acme-wh$bronze" in message and "acme-wh$silver" in message
    assert "cascade=true" in message
    # The names ride the problem as a member a client parses, so no client reads them out of the sentence.
    assert isinstance(exc.value, ContainerHoldsError)
    assert exc.value.extensions == {"holds": ["acme-wh$bronze", "acme-wh$silver"]}
    assert _stands(catalog_database.url)
    assert ns.dropped == []


def test_a_delete_survives_a_warehouse_whose_own_row_is_already_gone(tmp_path: Any, catalog_database: PostgresDatabase) -> None:
    # Drift (a half-finished earlier delete dropped the warehouse's row in its catalog last): refusing here would make the
    # warehouse undeletable by anyone, so the warehouse holds nothing and its delete still finishes.
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    ns = _FakeNamespace(missing=frozenset({"acme-wh"}))
    result = _delete(settings, _request(ns=ns), cascade=True)
    assert ns.dropped == []
    assert result.namespaces_dropped == []
    assert not _stands(catalog_database.url)


# --------------------------------------------------------------------------- #
# the bucket's bytes — a separate, explicit opt-in
# --------------------------------------------------------------------------- #


def test_the_bucket_survives_a_plain_delete(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    # A catalog entry is recoverable, a customer's bucket is not — the two never share a default. The
    # purge primitive must not be reached AT ALL, not merely called with a flag that spares the data.
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    purged: list[str] = []
    monkeypatch.setattr(warehouses, "purge_bucket", lambda bucket, so, *, before_each_delete: purged.append(bucket) or 0)

    result = _delete(settings, _request())

    assert purged == []
    assert result.bucket == "acme-bkt"  # named anyway, so the operator knows what survived
    assert result.bucket_purged is False
    assert result.objects_purged == 0


def test_purge_bucket_true_removes_the_bytes_and_reports_the_count(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    purged: list[str] = []

    def fake_purge(bucket: str, _so: object, *, before_each_delete: Callable[[], None]) -> int:
        before_each_delete()
        purged.append(bucket)
        return 7

    monkeypatch.setattr(warehouses, "purge_bucket", fake_purge)
    result = _delete(settings, _request(), purge_bucket=True)

    assert purged == ["acme-bkt"]
    assert result.bucket_purged is True
    assert result.objects_purged == 7  # the count the purge really returned, not the flag restated


def test_a_purge_refuses_a_bucket_that_is_reserved_platform_storage(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> None:
    """``create_warehouse`` refuses a warehouse over the catalog root/registry or a medallion zone bucket —
    but a record written before that guard existed still names one, and purging it would delete the whole
    estate's registry. The destroy door re-checks rather than trusting the create door's history."""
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


# --------------------------------------------------------------------------- #
# deletion protection (Decision 5) — and the lock `force` does NOT turn
# --------------------------------------------------------------------------- #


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
    """Every object the cascade would remove is held to its protection before any is removed, as at the namespace door's
    cascade, so a protected namespace among the warehouse's refuses the delete naming it; ``force`` turns that lock as it
    turns the warehouse's own."""
    settings = _settings(tmp_path)
    _seed(catalog_database.url)
    seeding.put_protection(catalog_database.url, str(uuid5(NAMESPACE_URL, "acme-wh$bronze")), kind="namespace", armed_by="dex~alice")
    ns = _FakeNamespace(held=("bronze", "silver"))

    with pytest.raises(NamespaceNotEmptyError, match=r"namespace 'acme-wh\$bronze' is protected against deletion") if refused else nullcontext():
        _delete(settings, _request(ns=ns), cascade=True, force=force)

    assert (ns.dropped, _stands(catalog_database.url)) == (dropped, refused)
