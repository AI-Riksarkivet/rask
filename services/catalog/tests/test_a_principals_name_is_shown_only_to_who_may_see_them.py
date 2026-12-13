"""A principal's name and email are served at ``POST /management/v1/principals/names`` only where the caller can already
see that principal's key (#900; owner, 2026-12-13, "Name where key is visible"): the person themself, the estate admin, a
role's assignee to a caller who lists the project's roles, and a member to a caller who lists the project's members.

The console holds principal keys (a grant's holder, a commit's author, an event's actor) and asks for the names behind
them. Every key asked is answered, a hidden one exactly as one with no profile, so the answer tells no caller whether a
principal it may not see exists. Driven through the catalog as deployed, a loopback Dex signing callers in, a real
OpenFGA deciding on a store of the test's own and the catalog's own database holding the profiles each sign-in wrote.
"""

import logging
from typing import Any

import psycopg
import pytest
from lance_namespace import ServiceUnavailableError

from lakehouse.governed import fga_reads
from lakehouse.governed.audit import AUDIT_LOGGER
from tests.control_emitter_double import ControlEmitterDouble
from tests.postgres_server import PostgresDatabase


NAMES = "/management/v1/principals/names"
#: The Lance Namespace spec's error codes a stock client reads (`spec.yaml`): a request it cannot serve as sent, and an
#: outage a retry may heal.
INVALID_INPUT, SERVICE_UNAVAILABLE = 13, 17
#: A role of ``acme``, whose assignees are members of the project through it.
ROLE_ID = "3c0e2a4f-5b6d-4e7f-8a9b-0c1d2e3f4a5b"
ROLE = f"role:{ROLE_ID}"
#: A service account's key: a machine's token gives no name.
MACHINE = "kubernetes~system:serviceaccount:ns:sa"
ASKED = ["dex~bob", "dex~rolf", "dex~carol", "dex~olle", "dex~nobody", MACHINE, "dex~alice"]
#: Every person signing in, and the name their token gives.
SIGNING_IN = {"alice": "Alice Andersson", "bob": "Bob Berg", "rolf": "Rolf Ros", "carol": "Carol Ceder", "olle": "Olle Ny"}


def _entry(key: str, *, shown: bool) -> dict[str, str | None]:
    """The answer for ``key``: its name and email when ``shown``, else none of either."""
    user = key.removeprefix("dex~")
    if not shown:
        return {"key": key, "display_name": None, "email": None}
    return {"key": key, "display_name": SIGNING_IN[user], "email": f"{user}@example.com"}


def test_a_principals_name_is_shown_to_itself_the_estate_admin_and_its_co_members_alone(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """alice, bob and olle are direct members of ``acme`` and rolf is through its role; gina is its security admin, carol
    a member of another project, and dana the security admin of eleven others. alice, a plain member, lists acme's roles
    and their assignees and not its members, so she is answered rolf's name and email and her own and not bob's; gina,
    who lists acme's members, is answered bob's, rolf's and alice's; carol, who shares no project with them, is answered
    none of theirs and her own, asking her own key alone too; the estate admin is answered every person's. olle, offboarded, a key nobody signed in as and a service account's key are answered with none to
    everyone. Every key asked is answered, in the order asked. Past the bound of membership checks the caller's later
    projects are not asked and the answer says so, the same whether a hidden key asked has a profile or not, and counted over the distinct keys asked; and an
    OpenFGA that does not answer is 503 for a hidden key and an unknown one alike, a caller asking its own key alone being
    answered without it. A key that is no principal key and a request past 100 keys are refused 400. Each answer is
    audited with how many keys were asked and named, never a name."""
    catalog, _ = administered
    for user, name in SIGNING_IN.items():
        assert catalog.client.get("/management/v1/me", headers=catalog.bearer(user, name=name)).status_code == 200
    catalog.store.write(
        *((catalog.person(user), "member", "project:acme") for user in ("alice", "bob", "olle")),
        (catalog.person("gina"), "security_admin", "project:acme"),
        (catalog.person("rolf"), "assignee", ROLE),
        (f"{ROLE}#assignee", "member", "project:acme"),
        (catalog.person("carol"), "member", "project:other"),
        *((catalog.person("dana"), "security_admin", f"project:p{i:02}") for i in range(11)),
    )
    with psycopg.connect(catalog_database.url) as connection:
        connection.execute("INSERT INTO rask.principals (principal, kind, deleted_by) VALUES ('dex~olle', 'person', 'dex~root')")
        connection.execute("INSERT INTO rask.roles (id, project, name, created_by) VALUES (%s, 'acme', 'stewards', 'dex~root')", (ROLE_ID,))

    def names(caller: str, keys: list[str]) -> Any:  # noqa: ANN401 — the door's answer
        return catalog.client.post(NAMES, json={"keys": keys}, headers=catalog.bearer(caller))

    def answered(caller: str, keys: list[str]) -> dict[str, Any]:
        answer = names(caller, keys)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def shown_to(*shown: str) -> dict[str, Any]:
        return {"names": [_entry(key, shown=key in shown) for key in ASKED], "complete": True}

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    assert answered("alice", ASKED) == shown_to("dex~rolf", "dex~alice")
    assert answered("gina", ASKED) == shown_to("dex~bob", "dex~rolf", "dex~alice")
    assert answered("carol", ASKED) == shown_to("dex~carol")
    assert answered("root", ASKED) == shown_to("dex~bob", "dex~rolf", "dex~carol", "dex~alice")
    assert answered("root", ["dex~olle"])["names"] == [_entry("dex~olle", shown=False)], "a departed principal is named to nobody"
    assert answered("carol", ["dex~carol"]) == {"names": [_entry("dex~carol", shown=True)], "complete": True}
    recorded = [
        {k: v for k, v in r.__dict__.items() if k in ("audit.subject", "audit.asked", "audit.named")}
        for r in caplog.records
        if getattr(r, "audit.action", None) == "principal_names"
    ]
    assert recorded == [
        {"audit.subject": "dex~alice", "audit.asked": 7, "audit.named": 2},
        {"audit.subject": "dex~gina", "audit.asked": 7, "audit.named": 3},
        {"audit.subject": "dex~carol", "audit.asked": 7, "audit.named": 1},
        {"audit.subject": "dex~root", "audit.asked": 7, "audit.named": 4},
        {"audit.subject": "dex~root", "audit.asked": 1, "audit.named": 0},
        {"audit.subject": "dex~carol", "audit.asked": 1, "audit.named": 1},
    ]

    # 100 keys leave room for ten of the eleven projects whose members dana lists: the answer is not complete, whether a
    # key asked has a profile or not.
    unknown = [f"dex~unknown{i:02}" for i in range(100)]
    for keys in (["dex~bob", *unknown[:99]], unknown):
        cut = answered("dana", keys)
        assert (cut["complete"], cut["names"][0]) == (False, _entry(keys[0], shown=False))

    # The bound counts the distinct keys asked: 90 keys sent with 10 of them twice leave room for all eleven projects.
    repeated = unknown[:90] + unknown[:10]
    assert answered("dana", repeated) == {"names": [_entry(key, shown=False) for key in repeated], "complete": True}

    def unanswered(*_: object, **__: object) -> bool:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(fga_reads, "check", unanswered)
    for keys in (["dex~bob"], ["dex~nobody"]):
        refused = names("carol", keys)
        assert (refused.status_code, refused.json().get("code")) == (503, SERVICE_UNAVAILABLE), keys
    assert answered("carol", ["dex~carol"])["names"] == [_entry("dex~carol", shown=True)]
    monkeypatch.undo()

    for refused in (names("root", ["bob"]), names("root", [f"dex~p{i}" for i in range(101)])):
        assert (refused.status_code, refused.json().get("code")) == (400, INVALID_INPUT)
