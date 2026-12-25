"""`GET /management/v1/me` tells a caller who they are, their standing and their projects.

An OpenFGA outage costs only the part that could not be read: the endpoint names it in `unanswered` and still answers.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from lance_namespace import ServiceUnavailableError, UnauthenticatedError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.authz.context import AuthzContext
from catalog.api.v1.endpoints import me as ep
from catalog.core.config import Settings
from lakehouse.database import Database
from lakehouse.governed import fga_resilience
from lakehouse.governed.idp_identity import PersonPrincipal
from lakehouse.governed.oidc import IDToken
from lakehouse.governed.principal import Principal
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from tests.callers import person
from tests.catalog_settings import catalog_settings, governed_settings
from tests.governed_catalog import governed_catalog_app


def _settings(*, fga_enabled: bool = False) -> Settings:
    return governed_settings() if fga_enabled else catalog_settings()


def _token(**claims: Any) -> PersonPrincipal:
    """alice with `claims` in her token. `tests.callers.person` cannot carry a `name` claim: its `name` is the subject."""
    return PersonPrincipal(principal=Principal(idp_id="dex", subject="alice"), claims=IDToken(iss="i", sub="alice", aud="lance", exp=1, iat=1, **claims))


#: What a failed write's own text may carry: the statement's bound parameters, the caller's email among them.
_BOUND = "alice@example.com"


class _UnansweredDatabase:
    """A catalog database that does not answer, and whose failure names a bound parameter."""

    @asynccontextmanager
    async def writing(self) -> AsyncGenerator[AsyncSession]:
        raise DatabaseUnansweredError(f"the statement's parameters were ({_BOUND!r})")
        yield


def _me(settings: Any, *, token: Any, client: Any = None) -> ep.MeResponse:
    database = cast(Database, _UnansweredDatabase())
    return asyncio.run(ep.get_me(context=AuthzContext(client=client, settings=settings, token=token), database=database))


@pytest.mark.parametrize("fga_enabled", [False, True])
def test_anonymous_is_401(fga_enabled: bool) -> None:
    # The handler refuses this itself, because the router's gate does nothing with OpenFGA off.
    with pytest.raises(UnauthenticatedError):
        _me(_settings(fga_enabled=fga_enabled), token=None, client=object() if fga_enabled else None)


def test_fga_off_dev_parity(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=ep.__name__):
        result = _me(_settings(), token=_token(name="Alice A", email="alice@example.com"))
    assert result.sub == "dex~alice"
    assert result.name == "Alice A" and result.email == "alice@example.com"
    assert (result.estate_admin, result.can_create_project) == (True, True)  # with OpenFGA off, every gate lets the caller through
    assert result.projects == []
    # The failure's text may hold the caller's email, so only its class is logged.
    (unwritten,) = [r for r in caplog.records if r.getMessage() == "principal_profile_not_written"]
    assert getattr(unwritten, "error_type", None) == "DatabaseUnansweredError"
    assert _BOUND not in str(unwritten.__dict__)


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    estate: Any = True,
    lists: dict[str, Any] | None = None,
) -> None:
    """Fake the two OpenFGA calls. A value of `estate` or `lists` that is an exception is raised."""
    lists = lists or {}

    async def _fake_check(_client: Any, *, user: str, relation: str, obj: str, **kw: Any) -> bool:
        assert kw == {"retry": fga_resilience.ONE_ATTEMPT}  # a retry would spend the lookup's budget
        if isinstance(estate, Exception):
            raise estate
        return bool(estate)

    async def _fake_list(_client: Any, *, user: str, relation: str, object_type: str, **kw: Any) -> Any:
        del object_type
        assert kw == {"retry": fga_resilience.ONE_ATTEMPT, "deadline_seconds": 3.0}
        outcome = lists.get(relation, [])
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, ep.fga_reads.ObjectListing):
            return outcome
        return ep.fga_reads.ObjectListing(objects=list(outcome), truncated=False)

    monkeypatch.setattr(ep.fga_reads, "check", _fake_check)
    monkeypatch.setattr(ep.fga_reads, "list_objects", _fake_list)


@pytest.mark.parametrize(
    ("held", "estate_admin", "can_create_project", "projects"),
    [
        pytest.param(
            [("owner", "estate:rask"), ("admin", "project:acme"), ("member", "project:globex")],
            True,
            False,
            [("acme", "admin"), ("globex", "member")],
            id="an-estate-owner-who-is-no-estate-admin-lists-an-admin-row-once-and-its-member-rows",
        ),
        pytest.param([("member", "project:acme")], False, False, [("acme", "member")], id="a-member-holding-nothing-estate-wide"),
        pytest.param([("admin", "estate:rask")], True, True, [], id="the-estate-admin-may-create-a-project"),
    ],
)
def test_the_caller_is_told_their_standing_and_their_projects(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    held: list[tuple[str, str]],
    estate_admin: bool,
    can_create_project: bool,
    projects: list[tuple[str, str]],
) -> None:
    """Projects the caller administers come first. The model makes an admin a member too, and that row is left out."""
    catalog = governed_catalog
    catalog.store.write(*((catalog.person("carol"), relation, obj) for relation, obj in held))

    answered = catalog.client.get("/management/v1/me", headers=catalog.bearer("carol"))

    assert answered.status_code == 200, answered.text
    me = answered.json()
    assert (me["estate_admin"], me["can_create_project"]) == (estate_admin, can_create_project), me
    assert [(project["project"], project["role"]) for project in me["projects"]] == projects, me


@pytest.mark.parametrize(
    ("env", "catalog_version", "read_only"),
    [
        pytest.param({"RASK_IMAGE_VERSION": "0.4.0", "LANCE_MAINTENANCE_READ_ONLY": "true"}, "0.4.0", True, id="a-released-image-in-a-window"),
        pytest.param({"RASK_IMAGE_VERSION": ""}, None, False, id="an-image-built-without-a-version"),
    ],
)
def test_the_caller_is_told_the_catalogs_version_and_whether_it_takes_writes(  # noqa: PLR0913 — the fixtures of a governed catalog
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    catalog_version: str | None,
    read_only: bool,
) -> None:
    with governed_catalog_app(openfga_store, dex_issuer, tmp_path, monkeypatch, **env) as catalog:
        answered = catalog.client.get("/management/v1/me", headers=catalog.bearer("carol"))

    me = answered.json()
    assert (answered.status_code, me.get("catalog_version"), me.get("read_only")) == (200, catalog_version, read_only), me


def test_estate_check_outage_degrades_to_false(monkeypatch: pytest.MonkeyPatch) -> None:
    # An outage must not show a caller admin pages.
    _wire(monkeypatch, estate=ServiceUnavailableError("down"), lists={"can_administer": ["project:acme"]})
    result = _me(_settings(fga_enabled=True), token=person("alice"), client=object())
    assert result.estate_admin is False
    assert [(p.project, p.role) for p in result.projects] == [("acme", "admin")]


@pytest.mark.parametrize(
    "member",
    [
        pytest.param(ServiceUnavailableError("down"), id="unanswered"),
        pytest.param(ep.fga_reads.ObjectListing(objects=["project:globex"], truncated=True, timed_out=True), id="cut-at-the-deadline"),
    ],
)
def test_one_relation_outage_degrades_only_that_list(monkeypatch: pytest.MonkeyPatch, member: Any) -> None:  # noqa: ANN401 — a listing or its failure
    _wire(monkeypatch, lists={"can_administer": ["project:acme"], "member": member})
    result = _me(_settings(fga_enabled=True), token=person("alice"), client=object())
    assert [(p.project, p.role) for p in result.projects] == [("acme", "admin")]
    assert result.unanswered == ["member_projects"]  # or an unread list would look like no membership


def test_a_lookup_that_never_answers_costs_the_other_three_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every lookup but the first list answers once all four are asked, so they are answered only when asked side by side."""
    monkeypatch.setattr(ep, "_LOOKUP_BUDGET_SECONDS", 1.0)
    all_asked = asyncio.Barrier(4)

    async def _once_all_are_asked(relation: str) -> None:
        await all_asked.wait()
        if relation == "can_administer":
            await asyncio.Event().wait()

    async def _check(_client: Any, *, relation: str, **_kw: Any) -> bool:
        await _once_all_are_asked(relation)
        return True

    async def _list(_client: Any, *, relation: str, **_kw: Any) -> Any:
        await _once_all_are_asked(relation)
        return ep.fga_reads.ObjectListing(objects=["project:acme"], truncated=False)

    monkeypatch.setattr(ep.fga_reads, "check", _check)
    monkeypatch.setattr(ep.fga_reads, "list_objects", _list)
    result = _me(_settings(fga_enabled=True), token=person("alice"), client=object())
    assert result.unanswered == ["admin_projects"]
    assert (result.estate_admin, result.can_create_project, [(p.project, p.role) for p in result.projects]) == (True, True, [("acme", "member")])
