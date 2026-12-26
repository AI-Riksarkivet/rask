"""The per-object access doors: a grant, a revoke, a check and the access graph, and the audit row a grant leaves."""

import asyncio
import logging
from typing import Any, cast

import pytest
from lance_namespace import ServiceUnavailableError, UnsupportedOperationError
from openfga_sdk.client import OpenFgaClient
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.v1.endpoints import access
from catalog.services.owed_control import NoControl
from lakehouse.governed.audit import AUDIT_LOGGER, AuditOutcome
from lakehouse.naming import UUID_PROPERTY
from lakehouse.problems.ns_errors import status_for
from tests.callers import person
from tests.catalog_settings import catalog_settings, governed_settings
from tests.unit.named_resolver import NamedResolver, uuid_of


def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user: str,
    relation: str,
    fga_type: str = "table",
    ident: str = "db1$users",
    outage: bool = False,
) -> tuple[access.AccessGrantResponse, list[Any]]:
    captured: list[Any] = []

    # The grant path reads a `role:` grantee's tenant to refuse a cross-tenant grant; an empty answer is an estate-wide role.
    async def fake_read(_client: object, _obj: str) -> list[object]:
        return []

    monkeypatch.setattr(access.fga_reads, "read_object_tuples", fake_read)

    async def fake_write(_client: object, tuples: list[object], **_kw: object) -> None:
        if outage:
            raise ServiceUnavailableError("fga down")
        captured.extend(tuples)

    monkeypatch.setattr(access.fga_writes, "write_tuples", fake_write)

    # The door asks whether the store holds the tuple before it writes; the store here holds nothing.
    async def fake_held(_granted: object) -> bool:
        return False

    monkeypatch.setattr(access.GrantedTuple, "held", fake_held)
    client = cast(OpenFgaClient, object())
    settings = governed_settings()
    token = person("alice")
    body = access.AccessGrantRequest(user=user, relation=relation)
    resp = asyncio.run(
        access._grant_access(
            AuthzContext(client=client, settings=settings, token=token),
            announcer=unfiled(NoControl()),
            resolver=NamedResolver(),
            target=access._AccessTarget(fga_type=fga_type, id=ident, body=body),
        )
    )
    return resp, captured


def test_a_grant_writes_its_grantee_as_named_and_a_revoke_deletes_the_tuple(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A qualified userset is written as given, since `user:role:…` matches no tuple; a principal key becomes its `user:`."""
    catalog, alice = governed_catalog, governed_catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    door = "/management/v1/namespace/lance_catalog$db/access"
    namespace = f"namespace:{catalog.client.post('/v1/namespace/lance_catalog$db/describe', json={}, headers=alice).json()['properties'][UUID_PROPERTY]}"
    before = catalog.store.tuples()

    for user, relation in (("role:project_admin#assignee", "reader"), ("dex~bob", "writer")):
        granted = catalog.client.post(f"{door}/grant", json={"user": user, "relation": relation}, headers=alice)
        assert (granted.status_code, granted.json()["granted"]) == (200, True), granted.text
    assert catalog.store.tuples() - before == {("role:project_admin#assignee", "reader", namespace), ("user:dex~bob", "writer", namespace)}

    revoked = catalog.client.post(f"{door}/revoke", json={"user": "dex~bob", "relation": "writer"}, headers=alice)

    assert (revoked.status_code, revoked.json()["granted"]) == (200, False), revoked.text
    assert catalog.store.tuples() - before == {("role:project_admin#assignee", "reader", namespace)}


def test_a_check_naming_a_relation_the_model_does_not_define_is_the_callers_invalid_input(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """400 code 13, not the 406 a deployment without authorization gives."""
    catalog = governed_catalog
    assert catalog.create_in_the_estate("alice", "db").status_code == 200

    answer = catalog.client.post(
        "/management/v1/namespace/lance_catalog$db/access/check", json={"user": "dex~gina", "relation": "not_a_real_relation"}, headers=catalog.bearer("alice")
    )

    assert (answer.status_code, answer.json()["code"]) == (400, 13), answer.text


@pytest.mark.parametrize(
    ("door", "user", "relation"),
    [
        pytest.param("revoke", "dex~root", "admin", id="a-revoke-of-the-admin"),
        pytest.param("grant", "dex~bob", "member", id="a-grant-of-member"),
    ],
)
def test_a_projects_admin_and_member_are_no_rung_of_the_access_door(administered: Any, door: str, user: str, relation: str) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its emitter double
    """Only the members door keeps a project's last administrator, so the access door refuses these two relations, which the
    model would otherwise let it write."""
    catalog, _ = administered
    created = catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root"))
    assert created.status_code in (200, 201), created.text
    held = {t for t in catalog.store.tuples() if t[2] == "project:acme"}
    assert (catalog.person("root"), "admin", "project:acme") in held, held

    answer = catalog.client.post(f"/management/v1/projects/acme/access/{door}", json={"user": user, "relation": relation}, headers=catalog.bearer("root"))

    left = {t for t in catalog.store.tuples() if t[2] == "project:acme"}
    assert (answer.status_code, answer.json()["code"], left) == (400, 13, held), answer.text


def test_the_auth_off_answer_stays_unsupported() -> None:
    """With authorization off the request is well formed and the deployment lacks the feature, so it is no 400."""
    client = cast(OpenFgaClient, object())
    settings = catalog_settings()
    token = person("alice")
    body = access.AccessCheckRequest(user="dex~gina", relation="can_read_data")
    with pytest.raises(UnsupportedOperationError) as exc:
        asyncio.run(
            access._access_check(
                AuthzContext(client=client, settings=settings, token=token), resolver=NamedResolver(), fga_type="table", id="db1$users", body=body
            )
        )
    assert status_for(exc.value.code) == 406


def test_a_graph_draws_each_grant_into_the_object_and_its_container_out_of_it(administered: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter double
    """A grant points from its subject to the table, with its rung and its expiry; `parent` points from the table to its namespace."""
    catalog, _ = administered
    alice = catalog.bearer("alice")
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    table, namespace = (f"{kind}:{catalog.uuid(kind, name, 'alice')}" for kind, name in (("table", "lance_catalog$db$t"), ("namespace", "lance_catalog$db")))
    catalog.store.write(("role:eng#assignee", "reader", table))
    box = {"name": "non_expired_grant", "context": {"grant_time": "2026-01-01T00:00:00Z", "grant_duration": "1h"}}
    catalog.ok("/management/v1/access/tuples", "root", json={"user": "dex~dave", "relation": "writer", "object": table, "condition": box})

    graph = catalog.client.post("/management/v1/table/lance_catalog$db$t/access/graph", json={}, headers=alice)
    of_the_namespace = catalog.ok("/management/v1/namespace/lance_catalog$db/access/graph", "alice", json={})

    assert graph.status_code == 200, graph.text
    body, owner = graph.json(), catalog.person("alice")
    assert (body["object"], body["name"]) == (table, "lance_catalog$db$t")
    assert {(node["id"], node["type"]) for node in body["nodes"]} == {
        (table, "table"),
        (owner, "user"),
        (catalog.person("dave"), "user"),
        ("role:eng#assignee", "role"),
        (namespace, "namespace"),
    }
    assert {(edge["source"], edge["target"], edge["relation"], edge.get("expires_at", "absent")) for edge in body["edges"]} == {
        (owner, table, "owner", None),
        (catalog.person("dave"), table, "writer", "2026-01-01T01:00:00Z"),
        ("role:eng#assignee", table, "reader", None),
        (table, namespace, "parent", None),
    }
    # The namespace's `child` tuple names the table, which neither holds a grant on it nor contains it.
    assert {(edge["source"], edge["target"], edge["relation"]) for edge in of_the_namespace["edges"]} == {
        (owner, namespace, "owner"),
        (namespace, "warehouse:lance_catalog", "parent"),
    }
    assert {node["id"] for node in of_the_namespace["nodes"]} == {namespace, owner, "warehouse:lance_catalog"}


def test_the_grant_audit_row_carries_full_provenance(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """An OpenFGA tuple does not carry its grantor, so only this row answers who granted what. The review query in
    `.claude/skills/openfga/references/grant-provenance.md` reads these field names."""
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER):
        _run(monkeypatch, user="dex~bob", relation="writer", ident="db1$users")

    rows = [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.__dict__.get("audit.action") == "access_grant"]
    assert rows, "the grant door emitted no access_grant audit row — provenance is unrecoverable"
    row = rows[-1]
    assert row["audit.subject"] == "dex~alice", "the GRANTOR is missing — this is the field the tuple cannot carry"
    assert row["audit.grantee"] == "user:dex~bob"
    assert row["audit.relation"] == "writer"
    assert row["audit.resource"] == f"table:{uuid_of('table', ['db1', 'users'])}"
    assert row["audit.outcome"] == AuditOutcome.SUCCESS


def test_a_failed_grant_is_audited_too_so_attempts_are_reviewable(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER), pytest.raises(ServiceUnavailableError):
        _run(monkeypatch, user="dex~bob", relation="writer", outage=True)

    rows = [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.__dict__.get("audit.action") == "access_grant"]
    assert rows and rows[-1]["audit.outcome"] == AuditOutcome.FAILURE
    assert rows[-1]["audit.subject"] == "dex~alice" and rows[-1]["audit.grantee"] == "user:dex~bob"
