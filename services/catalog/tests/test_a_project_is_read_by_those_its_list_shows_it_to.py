"""A project is read by the callers its list shows it to: its members, the estate's observers and whoever sees something in it.

Anybody else is answered what a missing project answers, so the door tells nobody which ids exist.
"""

import logging
from typing import Any

import httpx
import pytest

from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from tests.postgres_server import PostgresDatabase
from tests.seeding import put_provenance


PROJECT, ESTATE = "acme", "estate:rask"
#: The estate's owner, who made acme; a member of acme holding nothing on the estate; another owner of the estate, who
#: is no member of acme; and a signed-in person holding no grant.
OWNER, MEMBER, OBSERVER, STRANGER = "alice", "carol", "erin", "mallory"
#: One who may see acme and is no member of it; and one who, where a test grants it, reads a single table in it.
DESCRIBER, READER = "frank", "dave"
#: The one record of a list whose projects were each judged for the caller.
JUDGED = (AuditAction.AUTHZ_LISTING, AuditOutcome.SUCCESS, "can_get_metadata", "")
#: Two warehouses of acme: the one a reader's table is in, and one it sees nothing of.
OPEN, CLOSED = "wh-open", "wh-closed"


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """acme, made through its door by alice, who owns the estate as the catalog's declaration grants it, with carol a
    member of it, frank a describer of it and erin another owner of the estate."""
    catalog = governed_catalog
    catalog.store.write((catalog.person(OWNER), "admin", ESTATE), (catalog.person(OBSERVER), "owner", ESTATE))
    made = catalog.client.post("/management/v1/projects", json={"id": PROJECT}, headers=catalog.bearer(OWNER))
    assert made.status_code == 200, made.text
    catalog.store.write((catalog.person(MEMBER), "member", f"project:{PROJECT}"), (catalog.person(DESCRIBER), "describer", f"project:{PROJECT}"))
    return catalog


def _answer(response: httpx.Response) -> tuple[int, str, int, str]:
    """The status, media type, spec code and detail of a refusal."""
    body = response.json()
    return response.status_code, response.headers["content-type"], body["code"], body["detail"]


def _recorded(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str, str]]:
    """Every audit record the door wrote, as its action, outcome, the right or rights it names, and object: all but
    authentication's, which every request writes before any door runs."""
    written = [record.__dict__ for record in caplog.records if record.name == AUDIT_LOGGER]
    return sorted(
        (fields["audit.action"], fields["audit.outcome"], fields.get("audit.relation") or fields.get("audit.any_of", ""), fields["audit.resource"])
        for fields in written
        if fields["audit.action"] != AuditAction.AUTHN
    )


@pytest.mark.parametrize(
    ("caller", "opened_by"),
    [
        pytest.param(MEMBER, ("member", f"project:{PROJECT}"), id="a-member-who-observes-nothing-estate-wide"),
        pytest.param(OBSERVER, ("can_list_all_projects", ESTATE), id="an-estate-observer-who-is-no-member"),
        pytest.param(DESCRIBER, ("can_get_metadata", f"project:{PROJECT}"), id="one-who-may-see-it-and-is-no-member"),
    ],
)
def test_a_project_is_read_by_a_caller_its_list_shows_it_to(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    caller: str,
    opened_by: tuple[str, str],
) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    listed = estate.client.get("/management/v1/projects", headers=estate.bearer(caller))
    assert listed.status_code == 200, listed.text
    caplog.clear()

    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(caller))

    assert read.status_code == 200, read.text
    assert read.json() == next(listing for listing in listed.json()["projects"] if listing["project"] == PROJECT)
    assert _recorded(caplog) == [(AuditAction.AUTHZ, AuditOutcome.ALLOW, *opened_by)]


def test_a_caller_the_list_shows_nothing_is_answered_what_a_missing_project_answers(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    missing = estate.client.get("/management/v1/projects/ghost", headers=estate.bearer(OBSERVER))
    caplog.clear()

    refused = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(STRANGER))

    assert _answer(missing) == (404, "application/problem+json", 1, "project not found: ghost")
    assert _answer(refused) == (404, "application/problem+json", 1, f"project not found: {PROJECT}")
    any_of = f"can_list_all_projects@{ESTATE},member@project:{PROJECT},can_get_metadata@project:{PROJECT}"
    assert _recorded(caplog) == [(AuditAction.AUTHZ, AuditOutcome.DENY, any_of, f"project:{PROJECT}")]


def test_a_reader_of_one_table_sees_its_project_with_only_what_it_already_sees(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
) -> None:
    """acme holds two warehouses with a labelled table in each, and dave reads one of the tables.

    alice administers and protected the project. A member is shown their name, and both warehouses.
    """
    project = f"/management/v1/projects/{PROJECT}"
    held = {warehouse: estate.serve_warehouse({"id": warehouse, "project": PROJECT}) for warehouse in (OPEN, CLOSED)}
    for warehouse, label in ((OPEN, "shared"), (CLOSED, "secret")):
        estate.store.write((f"project:{PROJECT}", "project", f"warehouse:{warehouse}"), (f"warehouse:{warehouse}", "child", f"project:{PROJECT}"))
        estate.ok(f"/v1/namespace/{warehouse}$ns/create", OWNER, json={})
        estate.create_table(OWNER, f"{warehouse}$ns$t")
        put_provenance(catalog_database.url, estate.uuid("table", f"{warehouse}$ns$t", OWNER), author=f"dex~{OWNER}")
        estate.ok(f"{project}/labels/define", OWNER, json={"name": label, "scope": ["table"], "kind": "marker"})
        estate.ok(f"/management/v1/table/{warehouse}$ns$t/labels/set", OWNER, json={"name": label})
    estate.ok(f"{project}/protection", OWNER, json={"protected": True})
    estate.ok(f"/management/v1/table/{OPEN}$ns$t/access/grant", OWNER, json={"user": f"dex~{READER}", "relation": "reader"})
    batch = {"items": [{"kind": "project", "id": PROJECT, "relations": ["can_get_metadata", "can_administer"]}]}

    def get(path: str, caller: str, **params: str) -> httpx.Response:
        return estate.client.get(path, params=params, headers=estate.bearer(caller))

    def asked_of(caller: str) -> dict[str, Any]:
        """What each door that shows a project answers `caller`: its body, or the status of a refusal."""
        answers = {
            "described": get(project, caller),
            "listed": get("/management/v1/projects", caller),
            "commits": get(f"{project}/commits", caller),
            "grants": get(f"{project}/grants", caller),
            "labelled": get(f"{project}/labels/objects", caller),
            "secret": get(f"{project}/labels/objects", caller, label="secret"),
            "unknown": get(f"{project}/labels/objects", caller, label="unknown"),
            "definitions": get(f"{project}/labels", caller),
            "own": estate.client.post(f"{project}/access/my-permissions", headers=estate.bearer(caller)),
            "own-of-many": estate.client.post("/management/v1/access/my-permissions", json=batch, headers=estate.bearer(caller)),
        }
        return {door: answer.json() if answer.status_code == 200 else answer.status_code for door, answer in answers.items()}

    shown, whole, nothing = (asked_of(caller) for caller in (READER, MEMBER, STRANGER))

    in_full = {
        "project": PROJECT,
        "warehouses": [{"id": warehouse, "bucket": held[warehouse].bucket, "status": "active"} for warehouse in (CLOSED, OPEN)],
        "admins": [f"dex~{OWNER}"],
        "admins_unanswered": False,
        "protected": True,
        "protected_by": estate.person(OWNER),
        "managed_by": "self",
    }
    assert whole["described"] == whole["listed"]["projects"][0] == in_full
    in_part = in_full | {"warehouses": in_full["warehouses"][1:], "admins": None, "protected_by": None}
    assert shown["described"] == shown["listed"]["projects"][0] == in_part
    assert {commit["table"] for commit in shown["commits"]["commits"]} == {f"{OPEN}$ns$t"}
    assert [(grant["kind"], grant["name"], grant["relation"]) for grant in shown["grants"]["grants"]] == [("table", f"{OPEN}$ns$t", "reader")]
    assert [[held["id"] for held in shown[door]["objects"]] for door in ("labelled", "secret", "unknown")] == [[f"{OPEN}$ns$t"], [], []]
    assert shown["definitions"] == 404
    assert [action for action, held in shown["own"]["permissions"].items() if held] == ["can_get_metadata"]
    assert shown["own-of-many"]["results"][0]["permissions"] == {"can_get_metadata": True, "can_administer": False}
    assert nothing.pop("own-of-many")["results"][0]["permissions"] == {"can_get_metadata": False, "can_administer": False}
    assert nothing == dict.fromkeys(nothing, 404) | {"listed": {"projects": [], "page_token": None}, "grants": 403, "own": 403}


@pytest.mark.parametrize(
    ("caller", "listed", "recorded"),
    [
        pytest.param(
            OBSERVER,
            ["acme", "globex"],
            [(AuditAction.AUTHZ, AuditOutcome.ALLOW, "can_list_all_projects", ESTATE)],
            id="an-estate-observer-lists-every-tenant",
        ),
        pytest.param(MEMBER, ["acme"], [JUDGED], id="a-member-lists-the-registrys-projects-they-are-a-member-of"),
        pytest.param(DESCRIBER, ["acme"], [JUDGED], id="one-who-is-no-member-lists-the-projects-they-may-see"),
        pytest.param(STRANGER, [], [JUDGED], id="a-caller-holding-nothing-lists-nothing"),
    ],
)
def test_the_list_is_the_callers_projects(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    caplog: pytest.LogCaptureFixture,
    caller: str,
    listed: list[str],
    recorded: list[tuple[str, str, str, str]],
) -> None:
    """carol also holds a membership of `ghost`, a project the catalog has no record of, which must list nothing.

    A caller who does not see every project is answered the list all the same, so nothing is recorded as refused."""
    assert estate.client.post("/management/v1/projects", json={"id": "globex"}, headers=estate.bearer(OWNER)).status_code == 200
    estate.store.write((estate.person(MEMBER), "member", "project:ghost"))
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    answered = estate.client.get("/management/v1/projects", headers=estate.bearer(caller))

    assert answered.status_code == 200, answered.text
    assert (answered.json()["page_token"], [project["project"] for project in answered.json()["projects"]]) == (None, listed)
    assert _recorded(caplog) == recorded
