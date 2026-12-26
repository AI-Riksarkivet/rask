"""A principal's name and email are served only where the caller can already see that principal's key, or read a table they wrote.

A hidden key is answered exactly as one with no profile, so the names tell nobody whether that principal exists. `complete`
can tell a caller who reads more tables than OpenFGA lists, since it is false when a hidden key wrote many.
"""

import logging
import uuid
from typing import Any

import psycopg
import pytest
from lance_namespace import ServiceUnavailableError

from lakehouse.governed import fga_reads
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.governed.fga_resilience import expect_list_deadline
from tests.app_state import app_of
from tests.control_emitter_double import ControlEmitterDouble
from tests.postgres_server import PostgresDatabase
from tests.seeding import put_provenance, put_table, put_trash


NAMES = "/management/v1/principals/names"
#: The Lance Namespace spec's error codes a stock client reads (`spec.yaml`): a request it cannot serve as sent, and an
#: outage a retry may heal.
INVALID_INPUT, SERVICE_UNAVAILABLE = 13, 17
#: A role of `acme`, whose assignees are members of the project through it.
ROLE_ID = "3c0e2a4f-5b6d-4e7f-8a9b-0c1d2e3f4a5b"
ROLE = f"role:{ROLE_ID}"
#: A service account's key: a machine's token gives no name.
MACHINE = "kubernetes~system:serviceaccount:ns:sa"
ASKED = ["dex~bob", "dex~rolf", "dex~carol", "dex~olle", "dex~nobody", MACHINE, "dex~alice"]
#: Every person signing in, and the name their token gives.
SIGNING_IN = {"alice": "Alice Andersson", "bob": "Bob Berg", "rolf": "Rolf Ros", "carol": "Carol Ceder", "olle": "Olle Ny"}


def _entry(key: str, *, shown: bool) -> dict[str, str | None]:
    """The answer for `key`: its name and email when `shown`, else neither."""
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
    """alice, bob and olle are direct members of `acme`, and rolf is one through its role. alice, a plain member, may list the
    project's roles and so sees rolf, but not its members. gina, its security admin, may list those too. carol is in
    another project, dana is the security admin of eleven others, and olle has been offboarded."""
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
        connection.execute("INSERT INTO rask.projects (id) VALUES ('acme')")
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

    # The membership checks of one request are bounded: 100 keys leave room for ten of dana's eleven projects. The answer
    # says it is not complete, whether or not a key asked has a profile.
    unknown = [f"dex~unknown{i:02}" for i in range(100)]
    for keys in (["dex~bob", *unknown[:99]], unknown):
        cut = answered("dana", keys)
        assert (cut["complete"], cut["names"][0]) == (False, _entry(keys[0], shown=False))

    # The bound counts the distinct keys asked: 90 keys sent with 10 of them twice leave room for all eleven projects.
    repeated = unknown[:90] + unknown[:10]
    assert answered("dana", repeated) == {"names": [_entry(key, shown=False) for key in repeated], "complete": True}

    # A list cut at the deadline may lack some of dana's projects.
    expect_list_deadline(app_of(catalog.client).state.fga, 1e-6)
    assert answered("dana", repeated)["complete"] is False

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


def test_whoever_committed_to_a_table_is_named_to_those_who_may_read_it(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """alice is in no project. They read a table bob wrote on a branch and a trashed one carol wrote, and only describe the
    table rolf wrote. olle wrote eleven that stand, of which alice reads the last."""
    catalog, _ = administered
    for user, name in SIGNING_IN.items():
        assert catalog.client.get("/management/v1/me", headers=catalog.bearer(user, name=name)).status_code == 200
    of_bob, of_carol, of_rolf, *of_olle = (str(uuid.UUID(int=n)) for n in range(1, 15))
    for table in (of_bob, of_rolf, *of_olle):
        put_table(catalog_database.url, table, name=f"acme$ns${table}", location=f"s3://acme/{table}")
    put_trash(catalog_database.url, of_carol, name="acme$ns$dropped")
    put_provenance(catalog_database.url, of_bob, author="dex~bob", branch="draft")
    put_provenance(catalog_database.url, of_bob, author=MACHINE, version=2)
    put_provenance(catalog_database.url, of_carol, author="dex~carol")
    put_provenance(catalog_database.url, of_rolf, author="dex~rolf")
    # The first table of olle's is destroyed, so it has no row and is never judged.
    for table in (str(uuid.UUID(int=0)), *of_olle):
        put_provenance(catalog_database.url, table, author="dex~olle")
    readable = [(catalog.person("alice"), "reader", f"table:{table}") for table in (of_bob, of_carol, of_olle[-1])]
    catalog.store.write((catalog.person("alice"), "describer", f"table:{of_rolf}"), *readable)

    def answered(keys: list[str]) -> tuple[list[str], bool]:
        """The keys that were answered a name, and whether the answer is complete."""
        answer = catalog.ok(NAMES, "alice", json={"keys": keys})
        assert [entry["key"] for entry in answer["names"]] == keys
        assert all(entry == _entry(entry["key"], shown=True) for entry in answer["names"] if entry["display_name"] is not None)
        return [entry["key"] for entry in answer["names"] if entry["display_name"] is not None], answer["complete"]

    written = ["dex~bob", "dex~carol", "dex~rolf", "dex~olle", MACHINE, "dex~nobody"]
    shown = ["dex~bob", "dex~carol", "dex~olle"]
    unknown = [f"dex~unknown{i:02}" for i in range(100)]
    assert answered(written) == (shown, True)

    # OpenFGA cuts a longer list at its cap without saying so, so the tables a key wrote are judged instead: 1,000 checks
    # over 100 keys judge ten of olle's eleven, and over 90 keys all of them.
    monkeypatch.setattr(fga_reads, "LIST_OBJECTS_SERVER_CAP", len(readable))
    assert answered(written) == (shown, True)
    assert answered(written + unknown[:94]) == (shown[:2], False)
    assert answered(written + unknown[:84]) == (shown, True)

    catalog.store.delete(*readable)
    assert answered(written) == ([], True)
