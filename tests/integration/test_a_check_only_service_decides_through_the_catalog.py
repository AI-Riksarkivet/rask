"""A service asks the catalog's decision door whether a user may do something, and is answered only inside its own scope.

The scope is `decider` on the estate, or on one project. Another project's table is answered like one that does not
exist, so the service learns nothing outside its scope. `member_expander` lets a notifier list a project's members.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel, ConfigDict

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed import fga_reads
from lakehouse.governed.decider import DECISIONS_PREFIX, DecisionCheckResult, DecisionListUsersResult, TableDecision
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from tests import served_warehouses
from tests.governed_catalog import ROWS
from tests.live_server import serve
from tests.postgres_server import PostgresDatabase


#: The two projects, each mapped to its warehouse and the namespace in it, which holds one table, `<ns>$t`.
ACME, BETA = "acme", "beta"
_TENANTS: Final = frozendict({ACME: ("wh-acme", "wh-acme$lake"), BETA: ("wh-beta", "wh-beta$far")})
LAKE, FAR = "wh-acme$lake$t", "wh-beta$far$t"
#: The accounts that ask: a service of every project's, one of acme's, and a notifier.
ESTATE_SERVICE, ACME_SERVICE, NOTIFIER = "rask-sa-an-estate-service", "rask-sa-acme-service", "rask-sa-a-notifier"


def _account(sa: str) -> str:
    """The principal the catalog derives from `sa`'s token."""
    return f"kubernetes~system:serviceaccount:default:{sa}"


def _ok(answer: httpx.Response) -> httpx.Response:
    assert answer.status_code in (200, 201), f"{answer.request.method} {answer.request.url}: {answer.status_code} {answer.text}"
    return answer


class Estate(BaseModel):
    """The catalog's address, and each table's name with its uuid and its namespace's."""

    model_config = ConfigDict(frozen=True)

    url: str
    uuids: dict[str, tuple[str, str]]

    def asked(self, name: str) -> str:
        """The OpenFGA object to ask about: a table's by its uuid, anything else as `name`."""
        return f"table:{self.uuids[name][0]}" if name in self.uuids else name

    def decision(self, name: str, *, allowed: bool) -> TableDecision:
        """The door's answer about the table `name`, which holds uuids only when allowed."""
        if not allowed:
            return TableDecision(allowed=False)
        table, namespace = self.uuids[name]
        return TableDecision(allowed=True, table_uuid=table, namespace_uuid=namespace)


class Refused(BaseModel):
    """A refusal: its status and the spec's error code."""

    model_config = ConfigDict(frozen=True)

    status: int
    code: int


#: A route its caller holds no rung for, and a question the door does not answer.
_FORBIDDEN, _MALFORMED = Refused(status=403, code=15), Refused(status=400, code=13)


def _arrange(url: str, store: Any, dex_issuer: Any, database_url: str) -> dict[str, tuple[str, str]]:  # noqa: ANN401 — the root conftest's OpenFgaStore and DexIssuer
    """Make both projects as root, the estate admin, and grant through the doors.

    bob reads both tables and is a member of acme. acme's admin grants acme's service; root grants the other two.
    """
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
    """The catalog on a live socket, verifying people's and service accounts' tokens, holding both projects."""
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


#: The account asking, the question, and the answers or the refusal. `tables` asks by name, `objects` by uuid.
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
        expected_users = DecisionListUsersResult(users=answer, truncated=False)
        assert (answered.status_code, DecisionListUsersResult.model_validate_json(answered.content)) == (200, expected_users)


def test_a_name_is_decided_on_the_table_that_holds_it_now(
    estate: Estate,
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
) -> None:
    """A name that leads to no such table, or to one in a deactivated warehouse, is answered as not allowed, and the names
    beside it are still decided."""
    remade, dropped, free, warehouse = LAKE, "wh-acme$lake$gone", "wh-acme$lake$free", "wh-acme"
    readable = {"user": "dex~bob", "relation": "reader"}
    with httpx.Client(base_url=estate.url, timeout=30) as client:
        client.headers["Authorization"] = f"Bearer {dex_issuer.mint('root', connector='local', audience='lance-catalog')}"
        _ok(client.post(f"/v1/table/{remade}/drop", json={}))
        for table in (remade, dropped):
            _ok(client.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE}))
            _ok(client.post(f"/management/v1/table/{table}/access/grant", json=readable))
        now = _ok(client.post(f"/v1/table/{remade}/describe", json={})).json()["properties"][UUID_PROPERTY]
        _ok(client.post(f"/v1/table/{dropped}/drop", json={}))
        _ok(client.post(f"/management/v1/warehouses/{_TENANTS[BETA][0]}/deactivate"))
        client.headers["Authorization"] = f"Bearer {sa_issuer.mint(ESTATE_SERVICE, audience='rask-catalog')}"

        answered = client.post(
            f"{DECISIONS_PREFIX}/check", json={"user": "dex~bob", "relation": "can_read_data", "tables": [dropped, FAR, free, warehouse, remade]}
        )

    before, namespace = estate.uuids[remade]
    refused = dict.fromkeys((dropped, FAR, free, warehouse), TableDecision(allowed=False))
    assert now != before
    assert answered.status_code == 200, answered.text
    assert DecisionCheckResult.model_validate_json(answered.content).tables == {
        **refused,
        remade: TableDecision(allowed=True, table_uuid=now, namespace_uuid=namespace),
    }


@pytest.fixture
def a_passed_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deadline below any real answer's time, so the catalog reads each listing as one OpenFGA cut."""
    monkeypatch.setenv("RASK_FGA_LIST_DEADLINE_SECONDS", "0.000001")


def test_a_membership_openfga_may_have_cut_is_answered_truncated(
    a_passed_deadline: None,
    estate: Estate,
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
) -> None:
    headers = {"Authorization": f"Bearer {sa_issuer.mint(NOTIFIER, audience='rask-catalog')}"}

    answered = httpx.post(f"{estate.url}{DECISIONS_PREFIX}/list-users", json={"relation": "member", "object": f"project:{ACME}"}, headers=headers, timeout=30)

    assert (answered.status_code, answered.json().get("truncated")) == (200, True), answered.text


#: The most characters OpenFGA takes in an object it is asked about.
_LONGEST_OBJECT: Final = 256


@pytest.mark.parametrize(
    ("changed", "status", "recorded"),
    [
        pytest.param({"user": "bob"}, 400, [("failure", "question_refused", "bob")], id="a-user-that-is-no-principal-is-refused-on-the-record"),
        pytest.param({"objects": ["o" * _LONGEST_OBJECT]}, 200, [("success", None, "dex~bob")], id="the-longest-object"),
        pytest.param({"objects": ["o" * (_LONGEST_OBJECT + 1)]}, 400, [], id="an-object-past-openfgas-longest-is-never-recorded"),
        pytest.param({"tables": ["t" * 2049]}, 400, [], id="a-table-past-the-longest-identifier-is-never-recorded"),
    ],
)
def test_a_question_openfga_could_not_be_asked_is_refused(  # noqa: PLR0913 — the estate, its issuer, the log and the case
    estate: Estate,
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
    caplog: pytest.LogCaptureFixture,
    changed: dict[str, Any],
    status: int,
    recorded: list[tuple[str, str | None, str]],
) -> None:
    token = sa_issuer.mint(ESTATE_SERVICE, audience="rask-catalog")
    question = {"user": "dex~bob", "relation": "can_read_data", "objects": ["table:absent"]}
    with (
        caplog.at_level(logging.INFO, logger="lance.audit"),
        httpx.Client(base_url=f"{estate.url}{DECISIONS_PREFIX}", headers={"Authorization": f"Bearer {token}"}, timeout=30) as client,
    ):
        answered = client.post("/check", json=question | changed)

    decisions = [vars(record) for record in caplog.records if "audit.grantee" in vars(record)]
    kept = [(record["audit.outcome"], record.get("audit.reason"), record["audit.grantee"]) for record in decisions]
    assert (answered.status_code, kept) == (status, recorded)
    assert {record["audit.route"] for record in decisions} <= {f"POST {DECISIONS_PREFIX}/check"}


def test_an_outage_inside_a_decision_is_one_failure_on_the_record_and_no_partial_answer(
    estate: Estate,
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's issuer
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenFGA stops once it has answered the caller's own scope, before the user's permission is asked."""

    async def unanswered(*_args: Any, **_kwargs: Any) -> dict[str, bool]:  # noqa: ANN401 — fga_reads.batch_check's signature
        raise ServiceUnavailableError("OpenFGA did not answer")

    monkeypatch.setattr(fga_reads, "batch_check", unanswered)
    headers = {"Authorization": f"Bearer {sa_issuer.mint(ESTATE_SERVICE, audience='rask-catalog')}"}
    question = {"user": "dex~bob", "relation": "can_read_data", "tables": [LAKE, FAR]}

    with caplog.at_level(logging.INFO, logger="lance.audit"):
        answered = httpx.post(f"{estate.url}{DECISIONS_PREFIX}/check", json=question, headers=headers, timeout=30)

    kept = [(vars(record)["audit.outcome"], vars(record).get("audit.reason")) for record in caplog.records if "audit.grantee" in vars(record)]
    assert (answered.status_code, answered.json()["code"], kept) == (503, 17, [("failure", "authz_unavailable")]), answered.text
    assert {"allowed", "tables"}.isdisjoint(answered.json()), answered.text
