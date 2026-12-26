"""Reading projects, one or all: their warehouses and their administrators.

When OpenFGA cannot name the administrators, `admins` is null and `admins_unanswered` is true.
"""

import asyncio
from typing import Any
from unittest.mock import create_autospec

import pytest
from lance_namespace import InvalidInputError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient

from catalog.api.authz.context import AuthzContext
from catalog.api.pagination import MAX_LIST_LIMIT, ListingTokens
from catalog.api.v1.endpoints import projects as ep
from catalog.core.config import Settings
from lakehouse.governed import fga_provision
from tests import seeding
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase


def _settings(*, fga_enabled: bool = False) -> Settings:
    # With OpenFGA off every caller is allowed and no project names its administrators.
    return governed_settings() if fga_enabled else catalog_settings()


#: Two warehouses of acme and one of globex, acme made first. A row that names no status is active.
_WAREHOUSES: list[dict[str, str]] = [
    {"id": "wh-b", "bucket": "bkt-b", "project": "acme", "status": "deactivated"},
    {"id": "wh-a", "bucket": "bkt-a", "project": "acme"},
    {"id": "wh-g", "bucket": "bkt-g", "project": "globex", "status": "active"},
]


@pytest.fixture
def tenants(catalog_database: PostgresDatabase) -> None:
    """The rows of `_WAREHOUSES` and of their projects."""
    for record in _WAREHOUSES:
        seeding.put_warehouse(catalog_database.url, record)


_BOB = person("bob")


def _client() -> OpenFgaClient:
    """A client with the real one's signature. The tests replace the calls that would use it."""
    return create_autospec(OpenFgaClient, instance=True)


async def _listed(context: AuthzContext) -> list[ep.ProjectResponse]:
    """Every project the listing answers the caller of `context`, over all its pages."""
    shown: list[ep.ProjectResponse] = []
    token: str | None = None
    async with opened_catalog_database() as database:
        while True:
            page = await ep.list_projects(context=context, database=database, tokens=ListingTokens(lambda: b""), limit=MAX_LIST_LIMIT, page_token=token)
            shown.extend(page.projects)
            if (token := page.page_token) is None:
                return shown


def _list(settings: Any, *, token: Any = None, client: Any = None) -> list[ep.ProjectResponse]:  # noqa: ANN401 — a caller and an OpenFGA client of any kind
    return asyncio.run(_listed(AuthzContext(client=client, settings=settings, token=token)))


def _get(project_id: str, settings: Any, *, token: Any = None, client: Any = None) -> ep.ProjectResponse:  # noqa: ANN401 — a caller and an OpenFGA client of any kind
    async def _got() -> ep.ProjectResponse:
        async with opened_catalog_database() as database:
            context = AuthzContext(client=client, settings=settings, token=token)
            project = await ep.readable_project(project_id, context, database)
            return await ep.get_project(project=project, context=context, database=database)

    return asyncio.run(_got())


@pytest.mark.usefixtures("tenants")
def test_each_project_is_listed_in_its_order_of_creation_with_its_warehouses() -> None:
    result = _list(_settings())
    assert [p.project for p in result] == ["acme", "globex"]
    acme, globex = result
    assert [(w.id, w.bucket, w.status) for w in acme.warehouses] == [
        ("wh-a", "bkt-a", "active"),
        ("wh-b", "bkt-b", "deactivated"),
    ]
    assert [(w.id, w.bucket, w.status) for w in globex.warehouses] == [("wh-g", "bkt-g", "active")]
    assert acme.admins == [] and globex.admins == []


@pytest.mark.usefixtures("tenants")
def test_malformed_project_id_rejected() -> None:
    with pytest.raises(InvalidInputError):
        _get("Bad_ID!", _settings())


@pytest.mark.usefixtures("tenants")
def test_get_project_returns_list_shape() -> None:
    result = _get("acme", _settings())
    assert result.project == "acme"
    assert [w.id for w in result.warehouses] == ["wh-a", "wh-b"] and result.admins == []


def _an_estate_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer checks as if bob held `can_list_all_projects` on the estate and nothing else."""

    async def _observes(_client: OpenFgaClient, *, user: str, relation: str, obj: str, **_kw: Any) -> bool:
        return (user, relation, obj) == ("dex~bob", "can_list_all_projects", "estate:rask")

    monkeypatch.setattr(ep.fga_reads, "check", _observes)


@pytest.mark.usefixtures("tenants")
@pytest.mark.parametrize(
    ("deadline_seconds", "admins"),
    [
        pytest.param(3.0, [("acme", ["dex~alice", "dex~carol"], False), ("globex", [], False)], id="answered-in-time"),
        pytest.param(1e-6, [("acme", None, True), ("globex", None, True)], id="past-the-servers-deadline"),
    ],
)
def test_admins_are_the_projects_effective_administrators(
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    deadline_seconds: float,
    admins: list[tuple[str, list[str] | None, bool]],
) -> None:
    """An administrator may hold the rung directly or through a role. A member is not one.

    A list cut at the deadline may lack some of them, so it reads as unanswered."""
    openfga_store.write(
        ("user:dex~bob", "owner", "estate:rask"),
        ("user:dex~alice", "admin", "project:acme"),
        ("role:leads#assignee", "admin", "project:acme"),
        ("user:dex~carol", "assignee", "role:leads"),
        ("user:dex~dave", "member", "project:globex"),
    )

    async def _as_bob() -> list[ep.ProjectResponse]:
        async with fga_provision.make_client(
            openfga_store.url, openfga_store.store_id, openfga_store.model_id, token_file=None, list_deadline_seconds=deadline_seconds
        ) as client:
            return await _listed(AuthzContext(client=client, settings=_settings(fga_enabled=True), token=_BOB))

    result = asyncio.run(_as_bob())

    assert [(p.project, None if p.admins is None else sorted(p.admins), p.admins_unanswered) for p in result] == admins


@pytest.mark.usefixtures("tenants")
def test_admins_degrade_on_fga_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    _an_estate_observer(monkeypatch)

    async def _outage(*_a: Any, **_k: Any) -> list[str]:
        raise ServiceUnavailableError("authorization service unavailable")

    monkeypatch.setattr(ep.fga_reads, "list_users", _outage)
    result = _list(_settings(fga_enabled=True), token=_BOB, client=_client())
    assert [p.project for p in result] == ["acme", "globex"]
    assert [(p.admins, p.admins_unanswered) for p in result] == [(None, True), (None, True)]


@pytest.mark.usefixtures("tenants")
def test_admins_degrade_on_a_slow_fga(monkeypatch: pytest.MonkeyPatch) -> None:
    _an_estate_observer(monkeypatch)
    monkeypatch.setattr(ep, "_ADMINS_TIMEOUT_SECONDS", 0.05)

    async def _slow(*_a: Any, **_k: Any) -> list[str]:
        await asyncio.Event().wait()  # never answers, so only the budget can end the wait
        return ["alice"]

    monkeypatch.setattr(ep.fga_reads, "list_users", _slow)
    result = _list(_settings(fga_enabled=True), token=_BOB, client=_client())
    # Without the flag, this would read as a project nobody administers.
    assert [(p.project, p.admins, p.admins_unanswered) for p in result] == [("acme", None, True), ("globex", None, True)]
