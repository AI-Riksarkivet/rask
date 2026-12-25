"""A project is protected and retired by its admins alone.

Everybody else, the estate's owner included, is answered what a missing project answers, so the doors tell nobody which
ids exist.
"""

import logging
from typing import Any, Final

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.dependencies import get_control_emitter
from catalog.schemas import RoleRecord
from catalog.services import roles
from lakehouse.governed.audit import AUDIT_LOGGER, AuditOutcome
from lakehouse.naming import CONTROL_ID_RE
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from tests import seeding
from tests.control_emitter_double import ControlEmitterDouble
from tests.postgres_server import PostgresDatabase


PROJECT = "acme"
#: acme's admin, who made it as the estate's owner; a second admin of acme; a member of acme; another owner of the estate;
#: the account the finish door is asked by.
ADMIN, CO_ADMIN, MEMBER, ESTATE_OWNER, RECLAIMER = "alice", "dave", "carol", "erin", "maintenance"
#: What a retry of an unfinished delete asks on the estate root, by who retries: the admin who started it is authorized by
#: the delete's own record and asks nothing there.
ESTATE_ASKED: Final = frozendict(
    {
        CO_ADMIN: set(),
        ESTATE_OWNER: {(AuditOutcome.ALLOW, "can_finish_project_delete")},
        MEMBER: {(AuditOutcome.DENY, f"can_administer@project:{PROJECT},can_finish_project_delete@estate:rask")},
    }
)
#: The status, media type, spec code and detail of a refusal. A caller who may not administer acme gets the same answer as
#: for a project that does not exist.
NOT_FOUND = (404, "application/problem+json", 1, f"project not found: {PROJECT}")
#: The problem type of a refused delete of a protected container: what a client dispatches on, since the same door
#: answers the same code (3) for a project that still holds warehouses.
PROTECTED = "https://lance.org/problems/protectedcontainererror"
#: What a protected project's delete is answered without `force=true`: the remedy, named.
REFUSED_UNLESS_FORCED = (
    f"project '{PROJECT}' is protected against deletion. Pass force=true to override "
    "(protection only — the same authorization is still required), or clear the flag first."
)


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """acme, made through its door by alice, who owns the estate as the catalog's declaration grants it, with dave a
    second admin of acme, carol a member of it, and erin another owner of the estate."""
    catalog = governed_catalog
    catalog.store.write((catalog.person(ADMIN), "admin", "estate:rask"), (catalog.person(ESTATE_OWNER), "owner", "estate:rask"))
    made = catalog.client.post("/management/v1/projects", json={"id": PROJECT}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    catalog.store.write(
        (catalog.person(CO_ADMIN), "admin", f"project:{PROJECT}"),
        (catalog.person(MEMBER), "member", f"project:{PROJECT}"),
    )
    return catalog


def _protection_of(estate: Any) -> tuple[bool, str | None]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """acme's protection and who armed it, as its read answers them to the estate's owner."""
    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ADMIN))
    assert read.status_code == 200, read.text
    return read.json()["protected"], read.json().get("protected_by")


@pytest.mark.parametrize(
    ("armed", "caller", "project", "protected", "answered", "after"),
    [
        pytest.param(
            False,
            ADMIN,
            "Bad_Id",
            True,
            (400, "application/problem+json", 13, f"invalid project id 'Bad_Id': must match {CONTROL_ID_RE.pattern}"),
            (False, None),
            id="an-id-no-project-can-hold-is-refused",
        ),
        pytest.param(False, ADMIN, "ghost", True, (404, "application/problem+json", 1, "project not found: ghost"), (False, None), id="a-missing-project"),
        pytest.param(False, MEMBER, PROJECT, True, NOT_FOUND, (False, None), id="a-member-is-refused"),
        pytest.param(False, ESTATE_OWNER, PROJECT, True, NOT_FOUND, (False, None), id="the-estates-owner-is-refused"),
        pytest.param(False, ADMIN, PROJECT, True, (200, {"id": PROJECT, "protected": True}), (True, ADMIN), id="an-admin-arms-it"),
        pytest.param(True, CO_ADMIN, PROJECT, True, (200, {"id": PROJECT, "protected": True}), (True, ADMIN), id="re-arming-keeps-the-armer"),
        pytest.param(True, CO_ADMIN, PROJECT, False, (200, {"id": PROJECT, "protected": False}), (False, None), id="another-admin-clears-it"),
    ],
)
def test_only_its_admins_arm_and_clear_it(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    armed: bool,
    caller: str,
    project: str,
    protected: bool,
    answered: tuple[Any, ...],
    after: tuple[bool, str | None],
) -> None:
    if armed:
        assert estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(ADMIN)).status_code == 200

    answer = estate.client.post(f"/management/v1/projects/{project}/protection", json={"protected": protected}, headers=estate.bearer(caller))

    if answer.status_code == 200:
        assert (answer.status_code, answer.json()) == answered
    else:
        assert (answer.status_code, answer.headers["content-type"], answer.json()["code"], answer.json()["detail"]) == answered
    flag, armer = after
    assert _protection_of(estate) == (flag, armer and estate.person(armer))


@pytest.mark.parametrize(
    ("force", "answered", "read_after", "left_behind"),
    [
        pytest.param("false", (409, "application/problem+json", 3, REFUSED_UNLESS_FORCED), 200, True, id="refused-unless-forced"),
        pytest.param("true", (200, {"project": PROJECT, "tuples_revoked": 3}), 404, False, id="forced"),
    ],
)
def test_a_protected_projects_delete_is_refused_unless_forced(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    force: str,
    answered: tuple[Any, ...],
    read_after: int,
    left_behind: bool,
) -> None:
    """A delete also ends the project's maintenance policy and label definitions. A project created again under the id is
    another tenant, which anything kept under the id would govern."""
    seeding.put_policy(catalog_database.url, {"kind": "project", "id": PROJECT, "buckets": ["acme-lake"], "retain_versions": 1})
    defined = estate.client.post(
        f"/management/v1/projects/{PROJECT}/labels/define", json={"name": "pii", "scope": ["table"], "kind": "marker"}, headers=estate.bearer(ADMIN)
    )
    assert defined.status_code == 200, defined.text
    armed = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(CO_ADMIN))
    assert armed.status_code == 200, armed.text

    answer = estate.client.delete(f"/management/v1/projects/{PROJECT}", params={"force": force}, headers=estate.bearer(ADMIN))

    if answer.status_code == 200:
        assert (answer.status_code, answer.json()) == answered
    else:
        problem = answer.json()
        assert (answer.status_code, answer.headers["content-type"], problem["code"], problem["detail"], problem["type"]) == (*answered, PROTECTED)
    assert estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ADMIN)).status_code == read_after
    assert (seeding.read_policy(catalog_database.url, "project", PROJECT) is not None) is left_behind
    assert seeding.label_definitions(catalog_database.url, PROJECT) == (["pii"] if left_behind else [])
    if not left_behind:
        assert estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(ADMIN)).status_code == 200
        assert estate.client.get(f"/management/v1/projects/{PROJECT}/labels", headers=estate.bearer(ADMIN)).json() == []
        deleting = {
            name: estate.client.post(f"/management/v1/projects/{PROJECT}/labels/{name}/delete", headers=estate.bearer(ADMIN)) for name in ("pii", "never")
        }
        assert [(resp.status_code, resp.json()["code"], resp.json()["title"]) for resp in deleting.values()] == [
            (404, 1, "LabelNotFoundError"),
            (404, 1, "LabelNotFoundError"),
        ], deleting["pii"].text


@pytest.mark.parametrize(
    ("finisher", "answered", "finished"),
    [
        pytest.param(CO_ADMIN, 200, True, id="the-admin-who-started-it"),
        pytest.param(ESTATE_OWNER, 200, True, id="the-estates-owner"),
        pytest.param(MEMBER, 404, False, id="a-member-is-refused"),
    ],
)
def test_a_delete_that_failed_after_its_revoke_is_finished_by_its_retry(  # noqa: PLR0913 — the fixtures and the case
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: PostgresDatabase,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    finisher: str,
    answered: int,
    finished: bool,
) -> None:
    """A delete revokes the project's grants first, its caller's own among them, so a failure after that leaves a project no
    admin reaches. The admin who started it, whom the delete's record authorizes, or the estate's owner finishes it.
    The database fails here on the read of the project's roles."""
    listing = roles.list_roles

    async def unanswered_once(session: AsyncSession, project: str) -> list[RoleRecord]:
        monkeypatch.setattr(roles, "list_roles", listing)
        raise DatabaseUnansweredError

    monkeypatch.setattr(roles, "list_roles", unanswered_once)
    failed = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(CO_ADMIN))
    assert (failed.status_code, failed.json().get("code")) == (503, 17), failed.text
    announced = ControlEmitterDouble()
    estate.client.app.dependency_overrides[get_control_emitter] = lambda: announced

    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    retried = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(finisher))

    assert retried.status_code == answered, retried.text
    # The estate's owner finishes it on the estate verb for exactly that, and nobody is asked any other estate verb.
    asked_on_the_estate = {
        (fields["audit.outcome"], fields.get("audit.relation") or fields["audit.any_of"])
        for fields in (record.__dict__ for record in caplog.records if record.name == AUDIT_LOGGER)
        if fields["audit.resource"] == "estate:rask" or "@estate:rask" in fields.get("audit.any_of", "")
    }
    assert asked_on_the_estate == ESTATE_ASKED[finisher]
    assert (seeding.read_project(catalog_database.url, PROJECT) is None) is finished
    deleted = [(event.object_id, event.actor) for event in announced.events if event.action == "project_deleted"]
    assert deleted == ([(f"project:{PROJECT}", estate.person(finisher))] if finished else [])
