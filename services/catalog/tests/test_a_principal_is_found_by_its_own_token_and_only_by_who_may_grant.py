"""A principal's profile is what its own verified token said at `/management/v1/me`, and only a caller who may grant
somewhere finds it.

A grant names a principal by its key, which a granter cannot guess, so the catalog keeps names and emails to search by.
"""

import logging
from typing import Any

import psycopg
import pytest
from psycopg import sql

from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.governed.fga_resilience import expect_list_deadline
from tests.app_state import app_of
from tests.control_emitter_double import ControlEmitterDouble
from tests.postgres_server import ROLES, PostgresDatabase


PRINCIPALS = "/management/v1/principals/search"
#: The Lance Namespace spec's error codes a stock client reads (`spec.yaml`).
INVALID_INPUT, PERMISSION_DENIED = 13, 15


def _profiles(database: PostgresDatabase) -> dict[str, tuple[str | None, str | None, str]]:
    """Every profile, by principal: its name, its email and its kind, read as the server's superuser."""
    with psycopg.connect(database.url) as connection:
        rows = connection.execute("SELECT principal, display_name, email, kind FROM rask.principal_profiles").fetchall()
    return {principal: (name, email, kind) for principal, name, email, kind in rows}


def _seen(database: PostgresDatabase, principal: str) -> tuple[Any, Any]:
    with psycopg.connect(database.url) as connection:
        row = connection.execute("SELECT first_seen, last_seen FROM rask.principal_profiles WHERE principal = %s", (principal,)).fetchone()
    assert row is not None, principal
    return row[0], row[1]


def _seen_long_ago(database: PostgresDatabase, principal: str) -> None:
    """Move `principal`'s profile back past the interval a profile is written once in."""
    with psycopg.connect(database.url) as connection:
        connection.execute(
            "UPDATE rask.principal_profiles SET first_seen = first_seen - interval '16 minutes', last_seen = last_seen - interval '16 minutes' WHERE principal = %s",
            (principal,),
        )


def test_a_profile_is_written_from_the_callers_own_verified_token_and_changed_at_most_once_a_quarter_hour(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    catalog_database: PostgresDatabase,
) -> None:
    """The name is `name`, else `given_name` and `family_name`, else `preferred_username`, and `email` counts only where
    `email_verified` is true. A claim holding a character that cannot be shown as written is left out. A client signed in
    for itself is a machine and has no name, whatever its token says. A name nobody knew yet is found at once, while the
    email the same token changes waits, and an offboarded principal's row is not written for the name it lacks."""
    catalog, _ = administered
    signed_in = {
        "alice": {"name": "Alice Andersson"},
        "bob": {"given_name": "Bob", "family_name": "Berg", "preferred_username": "bobb"},
        "carol": {"preferred_username": "carol.c"},
        "dave": {"name": "Dave\u202eevil", "email": "dave\nbcc@example.com"},
        "erin": {"name": "Erin Ek", "email_verified": False},
        "frank": {},
    }
    for user, claims in signed_in.items():
        assert catalog.client.get("/management/v1/me", headers=catalog.bearer(user, **claims)).status_code == 200
    client_token = dex_issuer.mint_client("pipeline", audience="lance-catalog")
    assert catalog.client.get("/management/v1/me", headers={"Authorization": f"Bearer {client_token}"}).status_code == 200
    assert _profiles(catalog_database) == {
        "dex~alice": ("Alice Andersson", "alice@example.com", "person"),
        "dex~bob": ("Bob Berg", "bob@example.com", "person"),
        "dex~carol": ("carol.c", "carol@example.com", "person"),
        "dex~dave": (None, None, "person"),
        "dex~erin": ("Erin Ek", None, "person"),
        "dex~frank": (None, "frank@example.com", "person"),
        "dex-client~pipeline": (None, None, "machine"),
    }

    # As a sign-in that began after the next one, and committed while that one waited for the profile's lock, leaves the row.
    with psycopg.connect(catalog_database.url) as connection:
        connection.execute(
            "UPDATE rask.principal_profiles SET first_seen = now() + interval '1 minute', last_seen = now() + interval '1 minute' WHERE principal = 'dex~frank'"
        )
    named = catalog.bearer("frank", name="Frank Falk", email="frank@new.example")
    assert catalog.client.get("/management/v1/me", headers=named).status_code == 200
    found = catalog.client.post(PRINCIPALS, json={"search": "Frank Falk"}, headers=catalog.bearer("root"))
    assert found.json()["principals"] == [{"principal": "dex~frank", "display_name": "Frank Falk", "email": "frank@example.com", "kind": "person"}]

    assert catalog.client.delete("/management/v1/access/principals/dex~carol", headers=catalog.bearer("root")).status_code == 200
    offboarded = _seen(catalog_database, "dex~carol")
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("carol", name="Carol Coll")).status_code == 200
    assert (_profiles(catalog_database)["dex~carol"], _seen(catalog_database, "dex~carol")) == ((None, None, "person"), offboarded)

    first, last = _seen(catalog_database, "dex~alice")
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name="Alice Renamed")).status_code == 200
    assert (_profiles(catalog_database)["dex~alice"][0], _seen(catalog_database, "dex~alice")) == ("Alice Andersson", (first, last))
    _seen_long_ago(catalog_database, "dex~alice")
    before = _seen(catalog_database, "dex~alice")
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name="Alice Renamed")).status_code == 200
    after = _seen(catalog_database, "dex~alice")
    assert (_profiles(catalog_database)["dex~alice"][0], after[0], after[1] > before[1]) == ("Alice Renamed", before[0], True)


@pytest.mark.parametrize(
    ("claims", "kept"),
    [
        pytest.param({"email": None}, ("Alice Andersson", "alice@example.com"), id="claims-not-carried-keep-both"),
        pytest.param({"name": "Alice\u202eevil", "email": None}, (None, "alice@example.com"), id="a-name-that-cannot-be-shown-clears-the-name"),
        pytest.param({"email_verified": False}, ("Alice Andersson", None), id="an-unverified-address-clears-the-email"),
    ],
)
def test_a_later_token_changes_only_what_it_says_of_its_principal(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    claims: dict[str, object],
    kept: tuple[str | None, str | None],
) -> None:
    """A client that asks for fewer scopes gets a token without the name or the email. The issuer here signs a null email."""
    catalog, _ = administered
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name="Alice Andersson")).status_code == 200
    _seen_long_ago(catalog_database, "dex~alice")
    _, before = _seen(catalog_database, "dex~alice")

    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", **claims)).status_code == 200

    assert (_profiles(catalog_database)["dex~alice"][:2], _seen(catalog_database, "dex~alice")[1] > before) == (kept, True)


def test_only_a_caller_who_may_grant_finds_a_principal_by_its_name_email_or_key(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    catalog_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The estate admin, a project's security admin and a table's owner may grant. A member and a reader of a table may not.
    An offboarded principal whose profile still names it is found by its key alone, with no name or email. The text
    searched reaches neither the audit trail nor the log, since it may itself be a name."""
    catalog, _ = administered
    signing_in = (
        ("olle", "Olle Ny"),
        ("alice", "Alice Andersson"),
        ("alicia", "Alicia Ek"),
        ("ali", "Ali Khan"),
        ("aaron", "Aaron, deputy to dex~ali"),
        ("bob", "Bob Berg"),
    )
    for user, name in signing_in:
        assert catalog.client.get("/management/v1/me", headers=catalog.bearer(user, name=name)).status_code == 200
    catalog.store.write(
        (catalog.person("gina"), "security_admin", "project:acme"),
        (catalog.person("tom"), "owner", "table:7a1f0e2d-3c4b-4a59-8e6f-b7c8d9e0f1a2"),
        (catalog.person("carol"), "member", "project:acme"),
        (catalog.person("rita"), "reader", "table:7a1f0e2d-3c4b-4a59-8e6f-b7c8d9e0f1a2"),
    )

    def search(caller: str, **body: object) -> Any:  # noqa: ANN401 — the door's answer
        return catalog.client.post(PRINCIPALS, json=body, headers=catalog.bearer(caller))

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    # The key spelled exactly comes first, though aaron, whose name holds it, sorts before it.
    first = search("root", search="dex~ali", limit=2)
    assert first.status_code == 200, first.text
    assert [p["principal"] for p in first.json()["principals"]] == ["dex~ali", "dex~aaron"]
    rest = search("root", search="dex~ali", limit=2, page_token=first.json()["page_token"]).json()
    assert ([p["principal"] for p in rest["principals"]], rest.get("page_token")) == (["dex~alice", "dex~alicia"], None)
    assert search("gina", search="ANDERSSON").json()["principals"] == [
        {"principal": "dex~alice", "display_name": "Alice Andersson", "email": "alice@example.com", "kind": "person"}
    ]
    assert [p["principal"] for p in search("tom", search="bob@example").json()["principals"]] == ["dex~bob"]
    searched = [
        {k: v for k, v in r.__dict__.items() if k in ("audit.subject", "audit.search_length", "audit.served", "audit.search")}
        for r in caplog.records
        if getattr(r, "audit.action", None) == "principal_search"
    ]
    # The trail names only how long the text was: a name kept there would outlive the offboarding that erases it.
    assert searched == [
        {"audit.subject": "dex~root", "audit.search_length": 7, "audit.served": 2},
        {"audit.subject": "dex~root", "audit.search_length": 7, "audit.served": 2},
        {"audit.subject": "dex~gina", "audit.search_length": 9, "audit.served": 1},
        {"audit.subject": "dex~tom", "audit.search_length": 11, "audit.served": 1},
    ]

    with psycopg.connect(catalog_database.url) as connection:
        connection.execute("INSERT INTO rask.principals (principal, kind, deleted_by) VALUES ('dex~olle', 'person', 'dex~root')")
    assert search("root", search="Olle Ny").json()["principals"] == []
    assert search("root", search="dex~olle").json()["principals"] == [{"principal": "dex~olle", "kind": "person"}]

    with psycopg.connect(catalog_database.url, autocommit=True) as superuser:
        superuser.execute(sql.SQL("REVOKE SELECT ON rask.principal_profiles FROM {}").format(sql.Identifier(ROLES.catalog)))
        try:
            caplog.set_level(logging.ERROR)
            refused = search("root", search="Zebedee-the-searched")
        finally:
            superuser.execute(sql.SQL("GRANT SELECT ON rask.principal_profiles TO {}").format(sql.Identifier(ROLES.catalog)))
    assert (refused.status_code, refused.json()["code"]) == (500, 18)
    logged = [r.getMessage() + logging.Formatter().formatException(r.exc_info) if r.exc_info else r.getMessage() for r in caplog.records]
    assert any("permission denied for table principal_profiles" in line for line in logged), "the refusal is logged"
    assert [line for line in logged if "Zebedee-the-searched" in line] == [], "a refused statement's log names its bound values"

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    for caller in ("carol", "rita"):
        caplog.clear()
        refused = search(caller, search="alice")
        assert (refused.status_code, refused.json().get("code")) == (403, PERMISSION_DENIED), caller
        denied = [r.__dict__ for r in caplog.records if r.name == AUDIT_LOGGER and r.__dict__["audit.outcome"] == "deny"]
        # The rungs are asked of any object of a kind, so the record names the kind.
        rungs = "can_revoke_grant@project,can_grant_describer@warehouse,can_grant_describer@namespace,can_grant_describer@table"
        assert [(r["audit.resource"], r.get("audit.any_of")) for r in denied] == [("estate:rask", f"can_administer_authz@estate:rask,{rungs}")]
    # A list cut at the deadline may still name something tom may grant on. An empty one does not show that rita may grant nowhere.
    expect_list_deadline(app_of(catalog.client).state.fga, 1e-6)
    assert search("tom", search="alice").status_code == 200
    unproven = search("rita", search="alice")
    assert (unproven.status_code, unproven.json().get("code")) == (503, 17)
    for bad in ("ali\x00", "a" * 513):
        assert (search("root", search=bad).status_code, search("root", search=bad).json()["code"]) == (400, INVALID_INPUT)
