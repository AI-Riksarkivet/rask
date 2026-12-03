"""A check-only service asks the catalog's decision door and is answered only inside the scope it is granted ([[LH-442]], [[LH-563]]).

OpenFGA authorizes none of its callers, so a service holding an OpenFGA token can write any tuple. A client service that
only checks holds none and asks the catalog's decision door over HTTP, as a client would, presenting its pod's projected
`rask-catalog` token, against the real catalog app on a real socket, every decision the real model's on an OpenFGA store
of the test's own.

A service's scope is a grant to its own identity. A service serving every tenant holds `decider` on the estate root,
which the estate admin grants at the tuple door. A service serving one tenant holds `decider` on that
tenant's project alone, granted by the project's admin at the project's access door, and is answered about the
project's tables: another project's table is answered refused, exactly as a table that does not exist is, so the service
learns nothing outside its scope. A notifier holds `member_expander` on the estate root, which the estate admin grants at
the tuple door. What may be asked is closed: a role such as `writer` is not a question a decision answers, and neither is
a decision rung. The door refuses a route its caller holds no rung for 403 (code 15) and a question it does not answer
400 (code 13), each as a problem body carrying that code.

Arranged through the doors on a `dir` catalog: two projects, each holding one warehouse, whose record, project edge and
own catalog row are written where the warehouse door writes them (the door provisions a bucket), a namespace in it
through the namespace door and one table.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from pydantic import BaseModel, ConfigDict

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed.decider import DECISIONS_PREFIX, DecisionCheckResult, DecisionListUsersResult, TableDecision
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from tests import served_warehouses
from tests.governed_catalog import ROWS
from tests.live_server import serve
from tests.postgres_server import PostgresDatabase


#: The two tenants, each mapped to its warehouse and the namespace in it; each namespace holds one table, `<ns>$t`.
ACME, BETA = "acme", "beta"
_TENANTS: Final = frozendict({ACME: ("wh-acme", "wh-acme$lake"), BETA: ("wh-beta", "wh-beta$far")})
LAKE, FAR = "wh-acme$lake$t", "wh-beta$far$t"
#: The accounts that ask: a service serving every tenant, a service of acme's and a notifier.
ESTATE_SERVICE, ACME_SERVICE, NOTIFIER = "rask-sa-an-estate-service", "rask-sa-acme-service", "rask-sa-a-notifier"


def _account(sa: str) -> str:
    """The principal the catalog derives for ``sa``'s projected token."""
    return f"kubernetes~system:serviceaccount:default:{sa}"


def _ok(answer: httpx.Response) -> httpx.Response:
    assert answer.status_code in (200, 201), f"{answer.request.method} {answer.request.url}: {answer.status_code} {answer.text}"
    return answer


class Estate(BaseModel):
    """The catalog's address, and each table's name mapped to its uuid and its namespace's."""

    model_config = ConfigDict(frozen=True)

    url: str
    uuids: dict[str, tuple[str, str]]

    def asked(self, name: str) -> str:
        """The object a question names ``name`` by: a table's uuid object, or ``name`` itself for any other object."""
        return f"table:{self.uuids[name][0]}" if name in self.uuids else name

    def decision(self, name: str, *, allowed: bool) -> TableDecision:
        """The door's answer about the table ``name`` names: with its uuids only when allowed."""
        if not allowed:
            return TableDecision(allowed=False)
        table, namespace = self.uuids[name]
        return TableDecision(allowed=True, table_uuid=table, namespace_uuid=namespace)


class Refused(BaseModel):
    """The door's refusal of a question: the status it answers and the spec's code in its problem body."""

    model_config = ConfigDict(frozen=True)

    status: int
    code: int


#: A route its caller holds no rung for, and a question the door does not answer.
_FORBIDDEN, _MALFORMED = Refused(status=403, code=15), Refused(status=400, code=13)


def _arrange(url: str, store: Any, dex_issuer: Any, database_url: str) -> dict[str, tuple[str, str]]:  # noqa: ANN401 — the root conftest's OpenFgaStore and DexIssuer
    """root, the estate admin as the catalog's declaration grants it, makes both tenants through the doors (each warehouse as
    its create door provisions one, in the catalog's database at ``database_url``) and grants bob reading both tables and
    acme's membership; acme's admin grants acme's service the asking on acme, and the estate admin grants a service serving
    every tenant the asking and a notifier the expansion of members at the tuple door."""
    from catalog.core.config import get_settings

    store.write((user_object("dex~root"), "admin", "estate:rask"))
    settings = get_settings()
    root = {"Authorization": f"Bearer {dex_issuer.mint('root', connector='local', audience='lance-catalog')}"}
    uuids: dict[str, tuple[str, str]] = {}
    with httpx.Client(base_url=url, headers=root, timeout=30) as client:
        for project, (warehouse, namespace) in _TENANTS.items():
            _ok(client.post("/management/v1/projects", json={"id": project}))
            served_warehouses.serve_warehouse(database_url, settings, {"id": warehouse, "project": project})
            store.write((f"project:{project}", "project", f"warehouse:{warehouse}"))
            _ok(client.post(f"/v1/namespace/{namespace}/create", json={}))
            table = f"{namespace}$t"
            _ok(client.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}))
            _ok(client.post(f"/management/v1/table/{table}/access/grant", json={"user": "dex~bob", "relation": "reader"}))
            described = _ok(client.post(f"/v1/table/{table}/describe", json={})).json()["properties"]
            enclosing = _ok(client.post(f"/v1/namespace/{namespace}/describe", json={})).json()["properties"]
            uuids[table] = (described[UUID_PROPERTY], enclosing[UUID_PROPERTY])
        _ok(client.put(f"/management/v1/projects/{ACME}/members", json={"user": "dex~bob", "relation": "member"}))
        _ok(client.post("/management/v1/access/tuples", json={"user": user_object(_account(ESTATE_SERVICE)), "relation": "decider", "object": "estate:rask"}))
        _ok(client.post("/management/v1/access/tuples", json={"user": user_object(_account(NOTIFIER)), "relation": "member_expander", "object": "estate:rask"}))
        _ok(client.post(f"/management/v1/projects/{ACME}/access/grant", json={"user": _account(ACME_SERVICE), "relation": "decider"}))
    return uuids


@pytest.fixture
def estate(  # noqa: PLR0913 — the root conftest's fixtures
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's ServiceAccountIssuer
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_url: str,
    catalog_database: PostgresDatabase,
) -> Iterator[Estate]:
    """The catalog on a live socket, verifying people's and service accounts' tokens, deciding on the test's OpenFGA store,
    its tenants' warehouses on buckets of a moto server."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": '{"local": "dex"}',
        "RASK_SA_ISSUER": sa_issuer.issuer,
        "RASK_SA_AUDIENCE": "rask-catalog",
        "RASK_SA_FETCH_TOKEN_FILE": str(sa_issuer.fetch_token_file),
        "RASK_SA_CA_FILE": str(sa_issuer.ca_file),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    try:
        with serve(app) as url:
            yield Estate(url=url, uuids=_arrange(url, openfga_store, dex_issuer, catalog_database.url))
    finally:
        get_settings.cache_clear()


#: (the account asking, the question, its answer by what was asked, or the door's refusal). A table is asked about by
#: its name in `tables` and by its uuid object in `objects`.
_CASES = [
    pytest.param(ESTATE_SERVICE, ("tables", "can_read_data", [LAKE, FAR]), {LAKE: True, FAR: True}, id="an-estate-decider-decides-in-every-tenant"),
    pytest.param(ACME_SERVICE, ("tables", "can_read_data", [LAKE, FAR]), {LAKE: True, FAR: False}, id="another-tenants-table-is-answered-as-absent"),
    pytest.param(ACME_SERVICE, ("objects", "can_read_data", [LAKE, FAR]), {LAKE: True, FAR: False}, id="and-so-is-its-uuid"),
    pytest.param(NOTIFIER, ("list-users", "member", f"project:{ACME}"), ["dex~bob", "dex~root"], id="a-member-expander-expands"),
    pytest.param(ESTATE_SERVICE, ("list-users", "member", f"project:{ACME}"), _FORBIDDEN, id="an-estate-decider-may-not-expand-members"),
    pytest.param(NOTIFIER, ("list-users", "admin", f"project:{ACME}"), _MALFORMED, id="only-a-membership-userset-expands"),
    pytest.param(
        ESTATE_SERVICE,
        ("objects", "member", [f"project:{ACME}", f"project:{BETA}"]),
        {f"project:{ACME}": True, f"project:{BETA}": False},
        id="a-membership-is-a-question",
    ),
    pytest.param(ESTATE_SERVICE, ("objects", "writer", [LAKE]), _MALFORMED, id="a-role-is-not-a-question"),
    pytest.param(ESTATE_SERVICE, ("objects", "can_decide_access", ["estate:rask"]), _MALFORMED, id="the-decision-rungs-are-not-a-question"),
]


@pytest.mark.parametrize(("account", "question", "answer"), _CASES)
def test_a_check_only_service_is_answered_only_inside_its_scope(
    estate: Estate,
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
    account: str,
    question: tuple[Any, ...],
    answer: dict[str, bool] | list[str] | Refused,
) -> None:
    token = sa_issuer.mint(account, audience="rask-catalog")
    route, relation, asked = question
    if route == "list-users":
        path, body = "/list-users", {"relation": relation, "object": asked}
    else:
        path, body = "/check", {"user": "dex~bob", "relation": relation, route: [estate.asked(name) for name in asked] if route == "objects" else asked}
    with httpx.Client(base_url=f"{estate.url}{DECISIONS_PREFIX}", headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
        answered = client.post(path, json=body)

    if isinstance(answer, Refused):
        assert Refused(status=answered.status_code, code=answered.json()["code"]) == answer
    elif route == "tables":
        assert isinstance(answer, dict)
        expected = {name: estate.decision(name, allowed=allowed) for name, allowed in answer.items()}
        assert (answered.status_code, DecisionCheckResult.model_validate_json(answered.content).tables) == (200, expected)
    elif isinstance(answer, dict):
        expected_objects = {estate.asked(name): allowed for name, allowed in answer.items()}
        assert (answered.status_code, DecisionCheckResult.model_validate_json(answered.content).allowed) == (200, expected_objects)
    else:
        assert (answered.status_code, DecisionListUsersResult.model_validate_json(answered.content).users) == (200, answer)
