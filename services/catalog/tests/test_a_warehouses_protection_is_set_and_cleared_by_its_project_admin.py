"""The warehouse protection door asks what the delete it guards asks: `can_administer` on the warehouse's project.

Anyone else, the warehouse's owner included, is answered as for a missing warehouse, so the door does not tell which ids
exist.
"""

from typing import Any

import pytest


PROJECT, WAREHOUSE = "acme", "wh-acme"
#: acme's admin, who made it; a second admin of acme; the warehouse's direct owner; a member of acme.
ADMIN, CO_ADMIN, OWNER, MEMBER = "alice", "dave", "bob", "carol"
#: What a missing warehouse is answered: its status, media type and spec code.
NOT_FOUND = (404, "application/problem+json", 1)


@pytest.fixture
def estate(request: pytest.FixtureRequest) -> Any:
    """acme, made by alice, and its warehouse: dave a second admin of acme, bob the warehouse's owner, carol a member."""
    catalog = request.getfixturevalue("governed_catalog")
    catalog.store.write((catalog.person(ADMIN), "admin", "estate:rask"))
    made = catalog.client.post("/management/v1/projects", json={"id": PROJECT}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    catalog.store.write(
        (f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person(CO_ADMIN), "admin", f"project:{PROJECT}"),
        (catalog.person(OWNER), "owner", f"warehouse:{WAREHOUSE}"),
        (catalog.person(MEMBER), "member", f"project:{PROJECT}"),
    )
    return catalog


@pytest.mark.parametrize(
    ("armed", "caller", "protected", "answered", "after"),
    [
        pytest.param(False, OWNER, True, NOT_FOUND, (None, None), id="the-warehouse-owner-is-refused-arming"),
        pytest.param(False, MEMBER, True, NOT_FOUND, (None, None), id="a-project-member-is-refused-arming"),
        pytest.param(True, OWNER, False, NOT_FOUND, (True, ADMIN), id="the-warehouse-owner-is-refused-clearing"),
        pytest.param(False, ADMIN, True, (200, {"id": WAREHOUSE, "protected": True}), (True, ADMIN), id="an-admin-arms-it"),
        pytest.param(True, CO_ADMIN, True, (200, {"id": WAREHOUSE, "protected": True}), (True, ADMIN), id="re-arming-keeps-the-armer"),
        pytest.param(True, CO_ADMIN, False, (200, {"id": WAREHOUSE, "protected": False}), (None, None), id="another-admin-clears-it"),
    ],
)
def test_only_its_project_admins_arm_and_clear_it(
    estate: Any, armed: bool, caller: str, protected: bool, answered: tuple[Any, ...], after: tuple[bool | None, str | None]
) -> None:
    client, door = estate.client, f"/management/v1/warehouses/{WAREHOUSE}/protection"
    if armed:
        assert client.post(door, json={"protected": True}, headers=estate.bearer(ADMIN)).status_code == 200

    answer = client.post(door, json={"protected": protected}, headers=estate.bearer(caller))

    if answer.status_code == 200:
        assert (answer.status_code, answer.json()) == answered
    else:
        assert (answer.status_code, answer.headers["content-type"], answer.json()["code"]) == answered
    read = client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(ADMIN)).json()
    flag, armer = after
    assert (read.get("protected"), read.get("protected_by")) == (flag, armer and estate.person(armer))
