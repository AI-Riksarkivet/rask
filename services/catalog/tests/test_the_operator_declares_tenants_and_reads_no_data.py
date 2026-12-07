"""The declaring identity makes, marks, changes and releases what git declares, and reads no data (ADR 0235, [[XC-234]]).

One account holds `operator` on the estate root: the operator that reconciles the lakehouse resources a cluster holds
from git. Through the catalog's own doors it makes a project and marks it as git's, takes one that stands only when it
says `adopt`, and hands one back at its release door. While an object is git's, its doors admit that account and refuse
every other caller, the estate's administrator and the project's own admin included.

Against the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a store of the test's
own ([[LH-235]]).
"""

from typing import Any

import pytest
from announcement_filings import filed_doors


PROJECT = "acme"
#: The estate's administrator, who makes a project at its door and is then its admin; the account holding `operator` on
#: the estate root and nothing else.
ROOT, OPERATOR = "alice", "reconciler"
#: The refusal of a change to what git declares, as every door answers it: the spec's permission code and its reason.
GIT_OWNS_IT = (
    403,
    15,
    f"project:{PROJECT} is declared in git, which owns its status, deletion protection, delete profile and existence. "
    "Change its declaration in git; a door admits only the identity that reconciles it.",
)
#: The problem type of a declared create that found an object git does not declare: what the operator reports as a
#: conflict, and what `adopt` answers.
NOT_GITS = "https://lance.org/problems/notdeclaredbygiterror"


@pytest.fixture
def estate(administered: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter double
    """An estate alice administers, as the catalog's declaration grants it, with the declaring identity on its root; what
    its doors announce is filed and kept by a double."""
    catalog, _ = administered
    catalog.store.write((catalog.person(ROOT), "admin", "estate:rask"), (catalog.person(OPERATOR), "operator", "estate:rask"))
    return catalog


def _project(estate: Any, reader: str) -> dict[str, Any]:  # noqa: ANN401 — the conftest's GovernedCatalog
    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(reader))
    assert read.status_code == 200, read.text
    return read.json()


def _refusal(answer: Any) -> tuple[int, int, str]:  # noqa: ANN401 — an httpx Response
    """A refused request's status, its spec code and its detail."""
    body = answer.json()
    return answer.status_code, body["code"], body["detail"]


def test_the_operator_makes_a_project_git_declares_and_sets_its_protection(estate: Any) -> None:  # noqa: ANN401
    """The estate's administrator, who makes projects at this door, is refused a create of the one git declares, and
    is granted nothing on it."""
    made = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    made_again = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(ROOT))

    assert _refusal(made_again) == GIT_OWNS_IT
    assert (made.status_code, made.json()) == (200, {"project": PROJECT, "warehouses": [], "admins": [], "protected": False, "managed_by": "git"})
    assert (armed.status_code, armed.json()) == (200, {"id": PROJECT, "protected": True})
    assert _project(estate, OPERATOR) == {
        "project": PROJECT,
        "warehouses": [],
        "admins": [],
        "protected": True,
        "protected_by": estate.person(OPERATOR),
        "managed_by": "git",
    }


def test_a_project_is_marked_only_by_adopting_it_and_released_only_by_its_release(estate: Any, catalog_database: Any) -> None:  # noqa: ANN401
    """A project that stands is not the operator's to change by a create: a plain create is refused, a declared one
    answers that git does not declare it, and each leaves it as it stood and files nothing to announce."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    stood = _project(estate, ROOT)

    plain = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(OPERATOR))
    declared = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))
    filed = filed_doors(catalog_database.url, f"project:{PROJECT}")
    after_creates = _project(estate, ROOT)
    adopted = estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    released = estate.ok(f"/management/v1/projects/{PROJECT}/release", OPERATOR, json={})

    assert (plain.status_code, plain.json()["code"]) == (403, 15)
    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert read.status_code == 404, "the operator reads only what git declares"
    assert filed == []
    as_made = {"project": PROJECT, "warehouses": [], "admins": [f"dex~{ROOT}"], "protected": False, "managed_by": "self"}
    assert after_creates == stood == as_made | {"protected_by": None}
    assert adopted == as_made | {"managed_by": "git"}
    assert released == as_made


def test_a_project_git_declares_refuses_every_caller_but_the_operator(estate: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project, and is refused its protection, its delete and its release; the
    operator's delete retires it."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})

    protection = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(ROOT))
    delete = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ROOT))
    release = estate.client.post(f"/management/v1/projects/{PROJECT}/release", json={}, headers=estate.bearer(ROOT))
    stands = _project(estate, ROOT)
    retired = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))

    assert [_refusal(answer) for answer in (protection, delete, release)] == [GIT_OWNS_IT] * 3
    assert (stands["protected"], stands["managed_by"]) == (False, "git")
    assert (retired.status_code, retired.json()["project"]) == (200, PROJECT)
