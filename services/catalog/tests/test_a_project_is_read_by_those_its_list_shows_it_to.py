"""A project is read by the callers its list shows it to: its members and the estate's observers.

Anybody else is answered what a missing project answers, so the door tells nobody which ids exist.
"""

import logging
from typing import Any

import httpx
import pytest

from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome


PROJECT, ESTATE = "acme", "estate:rask"
#: The estate's owner, who made acme; a member of acme holding nothing on the estate; another owner of the estate, who
#: is no member of acme; and a signed-in person holding no grant.
OWNER, MEMBER, OBSERVER, STRANGER = "alice", "carol", "erin", "mallory"
#: The one record of a list whose projects were each judged for the caller.
JUDGED = (AuditAction.AUTHZ_LISTING, AuditOutcome.SUCCESS, "member", "")


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """acme, made through its door by alice, who owns the estate as the catalog's declaration grants it, with carol a
    member of it and erin another owner of the estate."""
    catalog = governed_catalog
    catalog.store.write((catalog.person(OWNER), "admin", ESTATE), (catalog.person(OBSERVER), "owner", ESTATE))
    made = catalog.client.post("/management/v1/projects", json={"id": PROJECT}, headers=catalog.bearer(OWNER))
    assert made.status_code == 200, made.text
    catalog.store.write((catalog.person(MEMBER), "member", f"project:{PROJECT}"))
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
    either = f"can_list_all_projects@{ESTATE},member@project:{PROJECT}"
    assert _recorded(caplog) == [(AuditAction.AUTHZ, AuditOutcome.DENY, either, f"project:{PROJECT}")]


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
