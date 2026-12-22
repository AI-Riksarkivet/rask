"""Who may add a member to a project, and what the grant writes."""

from typing import Any

import pytest


MEMBERS = "/management/v1/projects/acme/members"


@pytest.fixture
def acme(governed_catalog: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The project `acme`, created and so administered by root, the estate's admin."""
    catalog = governed_catalog
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    assert catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root")).status_code == 200
    return catalog


@pytest.mark.parametrize(
    ("caller", "status", "lands"),
    [
        pytest.param("root", 200, True, id="the-projects-admin-grants-and-a-bare-subject-is-the-user-it-names"),
        pytest.param("mallory", 403, False, id="a-caller-who-administers-nothing-is-refused-and-writes-nothing"),
    ],
)
def test_the_grant_door_writes_only_for_the_projects_admin(acme: Any, caller: str, status: int, lands: bool) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The grant names bob by the bare principal `dex~bob`, which is written as the user `user:dex~bob`."""
    before = acme.store.tuples()

    answered = acme.client.put(MEMBERS, json={"user": "dex~bob", "relation": "member"}, headers=acme.bearer(caller))

    assert answered.status_code == status, answered.text
    granted = ("user:dex~bob", "member", "project:acme")
    assert acme.store.tuples() - before == ({granted} if lands else set())
    if lands:
        assert ("user:dex~bob", "member", "self") in {(m["user"], m["relation"], m["managed_by"]) for m in answered.json()["members"]}
    else:
        assert answered.json()["code"] == 15, answered.text


def test_a_userset_is_granted_verbatim_and_a_held_grant_again_is_a_noop(acme: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Written as `user:role:x#assignee`, the grant would match nobody."""
    before = acme.store.tuples()
    for _ in range(2):
        for user in ("role:curators#assignee", "dex~bob"):
            answered = acme.client.put(MEMBERS, json={"user": user, "relation": "member"}, headers=acme.bearer("root"))
            assert answered.status_code == 200, answered.text

    assert acme.store.tuples() - before == {("role:curators#assignee", "member", "project:acme"), ("user:dex~bob", "member", "project:acme")}
