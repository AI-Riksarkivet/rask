"""A principal's profile is what its own verified token said at ``/management/v1/me``, and only a caller who may grant
somewhere finds it (#908).

A grant names a principal by its key, which a granter cannot guess, so the catalog keeps each principal's name and email
as its own token gave them, a row of ``rask.principal_profiles`` written at the one door the console calls at boot, at
most once a quarter of an hour, and serves them at ``POST /management/v1/principals/search`` to whoever could use the answer at a
grant door. Driven through the catalog as deployed, a loopback Dex signing callers in with the profile claims its
connector reports, a real OpenFGA deciding on a store of the test's own and the catalog's own database.
"""

import logging
from typing import Any

import psycopg
import pytest
from psycopg import sql

from lakehouse.governed.audit import AUDIT_LOGGER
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
    """Move ``principal``'s profile back past the interval a profile is written once in."""
    with psycopg.connect(database.url) as connection:
        connection.execute(
            "UPDATE rask.principal_profiles SET first_seen = first_seen - interval '16 minutes', last_seen = last_seen - interval '16 minutes' WHERE principal = %s",
            (principal,),
        )


def test_a_profile_is_written_from_the_callers_own_verified_token_at_most_once_a_quarter_hour(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    catalog_database: PostgresDatabase,
) -> None:
    """Each caller's own token names it: ``name``, else ``given_name`` and ``family_name``, else ``preferred_username``,
    and ``email`` where ``email_verified`` is true; a claim holding a character a reader cannot be shown as written is left out, and a client signed in
    for itself is a machine with no name, whatever its token says. A second sign-in inside the interval writes nothing,
    a changed name included; past it, the token's name then is written and ``first_seen`` stays."""
    catalog, _ = administered
    signed_in = {
        "alice": {"name": "Alice Andersson"},
        "bob": {"given_name": "Bob", "family_name": "Berg", "preferred_username": "bobb"},
        "carol": {"preferred_username": "carol.c"},
        "dave": {"name": "Dave\u202eevil", "email": "dave\nbcc@example.com"},
        "erin": {"name": "Erin Ek", "email_verified": False},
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
        "dex-client~pipeline": (None, None, "machine"),
    }

    first, last = _seen(catalog_database, "dex~alice")
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name="Alice Renamed")).status_code == 200
    assert (_profiles(catalog_database)["dex~alice"][0], _seen(catalog_database, "dex~alice")) == ("Alice Andersson", (first, last))
    _seen_long_ago(catalog_database, "dex~alice")
    before = _seen(catalog_database, "dex~alice")
    assert catalog.client.get("/management/v1/me", headers=catalog.bearer("alice", name="Alice Renamed")).status_code == 200
    after = _seen(catalog_database, "dex~alice")
    assert (_profiles(catalog_database)["dex~alice"][0], after[0], after[1] > before[1]) == ("Alice Renamed", before[0], True)


def test_only_a_caller_who_may_grant_finds_a_principal_by_its_name_email_or_key(
    administered: tuple[Any, ControlEmitterDouble],  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    catalog_database: PostgresDatabase,
) -> None:
    """The estate admin, a project's security admin and a table's owner may grant, so each is answered; a member and a
    reader of a table may not, and are refused 403 (15). A search matches a key, a name or an email whatever its case,
    the key it spells exactly first, a page at a time; a NUL or a text past a key's bound is refused 400. Each answer is
    audited as a read of identities, naming the length of the text searched and never the text. A principal holding a
    deletion record beside a profile that still names it, as an offboarding a release before the erasure leaves, is
    found by its key alone and answered with no name or email. A search the database refuses is answered 500 and logs no
    text it was given, since a statement's error names the statement and never its bound values."""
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
    # The trail names how long the text was, never the text: a name or an email outlives the offboarding that erases it.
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

    for caller in ("carol", "rita"):
        refused = search(caller, search="alice")
        assert (refused.status_code, refused.json().get("code")) == (403, PERMISSION_DENIED), caller
    for bad in ("ali\x00", "a" * 513):
        assert (search("root", search=bad).status_code, search("root", search=bad).json()["code"]) == (400, INVALID_INPUT)
