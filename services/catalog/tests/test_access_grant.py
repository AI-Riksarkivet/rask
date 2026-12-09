"""#72 grant/revoke — the MUTATE half of the access surface must be fail-closed and precise.

Pins: only a grantable BASE rung (owner/writer/reader/maintainer) may be written — a derived ``can_*`` action
or the structural ``parent`` edge is a 4xx, never a junk tuple; the grantee is resolved like access/check
(a principal key → ``user:…``, a qualified userset verbatim); grant writes, revoke deletes; an OpenFGA outage
propagates (fail-closed), never a silent no-op. Sync via ``asyncio.run`` — no async-plugin dependency.
"""

import asyncio
import logging
from typing import Any, cast

import pytest
from lance_namespace import InvalidInputError, ServiceUnavailableError, UnsupportedOperationError
from openfga_sdk.client import OpenFgaClient
from unfiled_announcer import unfiled

from catalog.api.authz.context import AuthzContext
from catalog.api.v1.endpoints import access
from lakehouse.events.control_emit import NoopControlEmitter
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

    # The grant path reads a `role:` grantee's tenant to refuse a cross-tenant grant ([[LH-062]]).
    # Answering EMPTY keeps these cases about what they test: an unscoped role is estate-wide, which is
    # the pass-through this file pins. The refusal itself has its own suite.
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
    # The FGA client and the control emitter are INJECTED now (catalog-api-09) — the helper no longer
    # digs either out of `request.app.state`, so the drive hands them over directly.
    client = cast(OpenFgaClient, object())
    settings = governed_settings()
    token = person("alice")
    body = access.AccessGrantRequest(user=user, relation=relation)
    resp = asyncio.run(
        access._grant_access(
            AuthzContext(client=client, settings=settings, token=token),
            announcer=unfiled(NoopControlEmitter()),
            resolver=NamedResolver(),
            target=access._AccessTarget(fga_type=fga_type, id=ident, body=body),
        )
    )
    return resp, captured


def test_a_grant_writes_its_grantee_as_named_and_a_revoke_deletes_the_tuple(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """On the real store: a qualified userset is written verbatim (never ``user:role:…``, which matches no tuple), a
    principal key becomes the one user it is, and a revoke deletes exactly the tuple it names and reports it no longer
    granted."""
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


def test_derived_can_relation_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # InvalidInput (400), not UnsupportedOperation (501): the rung NAME is client input — catalog-api-10.
    with pytest.raises(InvalidInputError):
        _run(monkeypatch, user="dex~bob", relation="can_read_data")


def test_a_check_naming_a_relation_the_model_does_not_define_is_the_callers_invalid_input(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The relation is the caller's input, so a name the model lacks is 400 code 13, as the estate admin's door answers it,
    not the 406 a deployment without the feature gives."""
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
    """The members door keeps a project's last administrator and its admin revision, so the access door, which the model's
    ``can_grant_admin`` and ``can_grant_member`` would otherwise reach, refuses the project's ``admin`` and ``member``."""
    catalog, _ = administered
    created = catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root"))
    assert created.status_code in (200, 201), created.text
    held = {t for t in catalog.store.tuples() if t[2] == "project:acme"}
    assert (catalog.person("root"), "admin", "project:acme") in held, held

    answer = catalog.client.post(f"/management/v1/projects/acme/access/{door}", json={"user": user, "relation": relation}, headers=catalog.bearer("root"))

    left = {t for t in catalog.store.tuples() if t[2] == "project:acme"}
    assert (answer.status_code, answer.json()["code"], left) == (400, 13, held), answer.text


def test_the_auth_off_answer_stays_unsupported() -> None:
    """The capability statement ("this stack runs auth-off") is genuinely UNSUPPORTED — it must NOT be
    swept into 400 by the bad-relation fix: the caller's request is well-formed, the deployment lacks
    the feature."""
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
    # The spec's UnsupportedOperationErrorResponse is 406, as Lance's own reference server maps ErrorCode::Unsupported.
    assert status_for(exc.value.code) == 406


def test_access_graph_builds_nodes_and_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    # #81: read_object_tuples → a one-hop graph. A grant tuple is an inbound edge subject→obj labelled with
    # the rung; the parent tuple is an outbound edge obj→parent. Both objects are the uuids the names resolve to.
    table = f"table:{uuid_of('table', ['db1', 't'])}"
    namespace = f"namespace:{uuid_of('namespace', ['db1'])}"
    tuples: list[Any] = [
        access.fga_writes.ClientTuple(user="user:dex~alice", relation="owner", object=table),
        access.fga_writes.ClientTuple(user="role:eng#assignee", relation="reader", object=table),
        access.fga_writes.ClientTuple(user=namespace, relation="parent", object=table),
    ]

    async def fake_read(_client: object, _obj: str) -> list[Any]:
        return tuples

    monkeypatch.setattr(access.fga_reads, "read_object_tuples", fake_read)
    client = cast(OpenFgaClient, object())
    settings = governed_settings()
    token = person("alice")
    resp = asyncio.run(
        access._access_graph(AuthzContext(client=client, settings=settings, token=token), resolver=NamedResolver(), fga_type="table", id="db1$t")
    )

    assert (resp.object, resp.name) == (table, "db1$t")
    assert {n.id for n in resp.nodes} == {table, "user:dex~alice", "role:eng#assignee", namespace}
    # the table node is typed from its prefix
    assert next(n for n in resp.nodes if n.id == table).type == "table"
    edges = {(e.source, e.target, e.relation) for e in resp.edges}
    assert ("user:dex~alice", table, "owner") in edges  # grant: subject → obj
    assert ("role:eng#assignee", table, "reader") in edges
    assert (table, namespace, "parent") in edges  # container: obj → parent


# --------------------------------------------------------------------------- #
# diff2 F10 item 11 — grant PROVENANCE: who gave this grant, not just who has it
# --------------------------------------------------------------------------- #


def test_the_grant_audit_row_carries_full_provenance(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """An OpenFGA tuple cannot carry its grantor, and `read_changes` cannot attribute an actor — so
    "who granted this?" is unanswerable from the authz store alone. That is a real OpenFGA limitation
    nobody has solved inside it, so the answer has to come from audit events.

    What makes it answerable HERE is that the grant door audits all four coordinates of the grant in
    one row: the grantor (`audit.subject`), the grantee, the relation, and the object. So a review
    joins on the grant's OWN IDENTITY — no timestamp-correlating the OpenFGA changelog against the
    audit stream, which is how diff2 F10 item 11 described the only available method and is harder
    than what the code actually supports.

    THIS TEST IS WHAT MAKES THE DOCUMENTED PROCEDURE TRUE. The sanctioned review query lives in
    `.claude/skills/openfga/references/grant-provenance.md`, and a procedure resting on field names
    that nothing pins is one refactor away from being fiction.
    """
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
    """An access review that only sees successes cannot distinguish "never attempted" from "attempted
    and refused by an outage" — and the second is the one worth asking about."""
    with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER), pytest.raises(ServiceUnavailableError):
        _run(monkeypatch, user="dex~bob", relation="writer", outage=True)

    rows = [{k: v for k, v in r.__dict__.items() if k.startswith("audit.")} for r in caplog.records if r.__dict__.get("audit.action") == "access_grant"]
    assert rows and rows[-1]["audit.outcome"] == AuditOutcome.FAILURE
    assert rows[-1]["audit.subject"] == "dex~alice" and rows[-1]["audit.grantee"] == "user:dex~bob"


# --------------------------------------------------------------------------- #
# [[LH-055]] — the classification vocabulary has a door of its own
# --------------------------------------------------------------------------- #
