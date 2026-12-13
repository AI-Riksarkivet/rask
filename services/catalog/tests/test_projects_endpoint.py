"""The tenant read doors (``GET /management/v1/projects[/{id}]``, endpoints/projects.py), each project a row of the
catalog's database with the warehouses that stand in it.

Drives the handlers directly (no TestClient) over the test's own database. Pins the design decisions: the list is the
caller's projects (every tenant for an estate observer, ``can_list_all_projects`` on the fixed root object; otherwise the
projects the caller is a ``member`` of); with FGA off one tenant's read answers the list's shape, and a malformed id is
refused before any lookup; ``admins`` degrades to ``[]`` when FGA is off or the ``list_users`` lookup is unavailable.
"""

import asyncio
from typing import Any
from unittest.mock import create_autospec

import pytest
from lance_namespace import InvalidInputError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.pagination import MAX_LIST_LIMIT
from catalog.api.v1.endpoints import projects as ep
from catalog.core.config import Settings
from lakehouse.governed import fga_provision
from tests import seeding
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase


def _settings(*, fga_enabled: bool = False, fga_root_object: str = "warehouse:lance_catalog") -> Settings:
    # fga_enabled=False: every authorization decision allows (``decisions.authorization`` answers None) and
    # _admins_for degrades to []; the list's own check is asserted with FGA on below.
    build = governed_settings if fga_enabled else catalog_settings
    return build(fga_root_object=fga_root_object)


#: acme's two warehouses and globex's one, acme made first; a row naming no status stands active.
_WAREHOUSES: list[dict[str, str]] = [
    {"id": "wh-b", "bucket": "bkt-b", "project": "acme", "status": "deactivated"},
    {"id": "wh-a", "bucket": "bkt-a", "project": "acme"},
    {"id": "wh-g", "bucket": "bkt-g", "project": "globex", "status": "active"},
]


@pytest.fixture
def tenants(catalog_database: PostgresDatabase) -> None:
    """``_WAREHOUSES`` as rows of the catalog's database, each with its project's."""
    for record in _WAREHOUSES:
        seeding.put_warehouse(catalog_database.url, record)


_BOB = person("bob")


def _client() -> OpenFgaClient:
    """A client carrying the real one's signature; the FGA calls these tests answer are replaced on `ep.fga`."""
    return create_autospec(OpenFgaClient, instance=True)


async def _listed(context: AuthzContext) -> list[ep.ProjectResponse]:
    """Every page of the project listing ``context``'s caller is answered."""
    shown: list[ep.ProjectResponse] = []
    token: str | None = None
    async with opened_catalog_database() as database:
        while True:
            page = await ep.list_projects(context=context, database=database, limit=MAX_LIST_LIMIT, page_token=token)
            shown.extend(page.projects)
            if (token := page.page_token) is None:
                return shown


def _list(settings: Any, *, token: Any = None, client: Any = None) -> list[ep.ProjectResponse]:  # noqa: ANN401 — a caller and an OpenFGA client of any kind
    return asyncio.run(_listed(AuthzContext(client=client, settings=settings, token=token)))


def _get(project_id: str, settings: Any, *, token: Any = None, client: Any = None) -> ep.ProjectResponse:  # noqa: ANN401 — a caller and an OpenFGA client of any kind
    async def _got() -> ep.ProjectResponse:
        async with opened_catalog_database() as database:
            return await ep.get_project(context=AuthzContext(client=client, settings=settings, token=token), database=database, project_id=project_id)

    return asyncio.run(_got())


# ── each project with the warehouses that stand in it ─────────────────────────────────────────────────


@pytest.mark.usefixtures("tenants")
def test_each_project_is_listed_in_its_order_of_creation_with_its_warehouses() -> None:
    result = _list(_settings())
    # Deterministic: projects in their order of creation, warehouses by id; a row naming no status reads "active".
    assert [p.project for p in result] == ["acme", "globex"]
    acme, globex = result
    assert [(w.id, w.bucket, w.status) for w in acme.warehouses] == [
        ("wh-a", "bkt-a", "active"),
        ("wh-b", "bkt-b", "deactivated"),
    ]
    assert [(w.id, w.bucket, w.status) for w in globex.warehouses] == [("wh-g", "bkt-g", "active")]
    assert acme.admins == [] and globex.admins == []  # FGA off → degraded, never fabricated


@pytest.mark.usefixtures("tenants")
def test_malformed_project_id_rejected() -> None:
    with pytest.raises(InvalidInputError):  # DNS-safe id shape enforced before any lookup
        _get("Bad_ID!", _settings())


@pytest.mark.usefixtures("tenants")
def test_get_project_returns_list_shape() -> None:
    result = _get("acme", _settings())
    assert result.project == "acme"
    assert [w.id for w in result.warehouses] == ["wh-a", "wh-b"] and result.admins == []


# ── admins: fga_reads.list_users on project:<id>#can_administer, degrading — never a 500 ───────────────────


def _an_estate_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    """bob holds ``can_list_all_projects`` on the estate root, so he lists every tenant: the check answers as a store
    holding that one tuple would, and no for anything else."""

    async def _observes(_client: OpenFgaClient, *, user: str, relation: str, obj: str, **_kw: Any) -> bool:
        return (user, relation, obj) == ("dex~bob", "can_list_all_projects", "warehouse:lance_catalog")

    monkeypatch.setattr(ep.fga_reads, "check", _observes)


@pytest.mark.usefixtures("tenants")
def test_admins_are_the_projects_effective_administrators(openfga_store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """``admins`` is ``can_administer`` on each project as the real model derives it: a direct admin and a role's
    assignee alike, and nobody who is only a member. bob observes the estate, so he lists every tenant."""
    openfga_store.write(
        ("user:dex~bob", "owner", "estate:rask"),
        ("user:dex~alice", "admin", "project:acme"),
        ("role:leads#assignee", "admin", "project:acme"),
        ("user:dex~carol", "assignee", "role:leads"),
        ("user:dex~dave", "member", "project:globex"),
    )
    settings = _settings(fga_enabled=True, fga_root_object="estate:rask")

    async def _as_bob() -> list[ep.ProjectResponse]:
        async with fga_provision.make_client(openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None) as client:
            return await _listed(AuthzContext(client=client, settings=settings, token=_BOB))

    result = asyncio.run(_as_bob())

    assert [(p.project, sorted(p.admins)) for p in result] == [("acme", ["dex~alice", "dex~carol"]), ("globex", [])]


@pytest.mark.usefixtures("tenants")
def test_admins_degrade_on_fga_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    # An OpenFGA outage during the admins lookup degrades to [] — the rows' facts still serve;
    # it must never surface as a 500/503 (the estate gate already ran fail-closed before this point).
    _an_estate_observer(monkeypatch)

    async def _outage(*_a: Any, **_k: Any) -> list[str]:
        raise ServiceUnavailableError("authorization service unavailable")

    monkeypatch.setattr(ep.fga_reads, "list_users", _outage)
    result = _list(_settings(fga_enabled=True), token=_BOB, client=_client())
    assert [p.project for p in result] == ["acme", "globex"]
    assert [(p.admins, p.admins_unanswered) for p in result] == [([], True), ([], True)]  # empty for want of an answer, and said so


@pytest.mark.usefixtures("tenants")
def test_admins_degrade_on_a_slow_fga(monkeypatch: pytest.MonkeyPatch) -> None:
    # A BROWNOUT (slow, not down): a lookup that outlives the per-call budget must degrade to [] on
    # expiry — never ride the wrapper's retry ladder toward the caller's request deadline.
    _an_estate_observer(monkeypatch)
    monkeypatch.setattr(ep, "_ADMINS_TIMEOUT_SECONDS", 0.05)

    async def _slow(*_a: Any, **_k: Any) -> list[str]:
        await asyncio.sleep(0.5)  # well past the (shrunk) budget
        return ["alice"]

    monkeypatch.setattr(ep.fga_reads, "list_users", _slow)
    result = _list(_settings(fga_enabled=True), token=_BOB, client=_client())
    assert [p.project for p in result] == ["acme", "globex"]
    assert all(p.admins == [] for p in result)  # degraded per project, response still whole
