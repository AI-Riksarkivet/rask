"""Who may grant, revoke, list, check and graph a warehouse's rungs at its access doors.

A listing, a check of someone else and the graph ask `can_read_assignments`, since each discloses who holds what. A
grant that would raise the caller's own access is refused, also to a holder of `manage_grants`.
"""

from typing import Any

import pytest


PROJECT, WAREHOUSE = "acme", "wh-acme"
#: acme's admin, who made it; a member of acme; a holder of `manage_grants` on the warehouse alone; the grantee.
ADMIN, MEMBER, GRANTER, GRANTEE = "alice", "carol", "judy", "erin"
#: A refusal: its status and spec code (PermissionDenied).
REFUSED = (403, 15)
#: What a door answered: a refusal's status and code, a grant's or revoke's body, who a listing names on `can_create_table`,
#: a check's verdict, or the graph's edges from the grantee.
type Answered = tuple[int, int] | dict[str, object] | list[str] | bool | list[tuple[str, str, str]]


@pytest.fixture
def estate(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Any:
    """acme, made by alice, and its warehouse: carol a member of acme, judy holding `manage_grants` on the warehouse."""
    catalog = request.getfixturevalue("governed_catalog")
    catalog.store.write((catalog.person(ADMIN), "admin", "estate:rask"))
    made = catalog.client.post("/management/v1/projects", json={"id": PROJECT}, headers=catalog.bearer(ADMIN))
    assert made.status_code == 200, made.text
    catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    catalog.store.write(
        (f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"),
        (catalog.person(MEMBER), "member", f"project:{PROJECT}"),
        (catalog.person(GRANTER), "manage_grants", f"warehouse:{WAREHOUSE}"),
    )
    return catalog


def _held(estate: Any, user: str) -> set[str]:
    """The rungs `user` holds directly on the warehouse, except the `manage_grants` the fixture gave judy."""
    return {relation for held, relation, obj in estate.store.tuples() if held == estate.person(user) and obj == f"warehouse:{WAREHOUSE}"} - {"manage_grants"}


def _answered(door: str, answer: Any) -> Answered:
    """What `door` answered, in the shape each case states."""
    if answer.status_code != 200:
        return (answer.status_code, answer.json()["code"])
    if door == "list":
        return next(grants["users"] for grants in answer.json()["grants"] if grants["relation"] == "can_create_table")
    if door == "check":
        return answer.json()["allowed"]
    if door == "graph":
        return sorted((edge["source"], edge["relation"], edge["target"]) for edge in answer.json()["edges"] if edge["source"] == f"user:dex~{GRANTEE}")
    return answer.json()


def _granted(relation: str, *, granted: bool, user: str = GRANTEE) -> dict[str, object]:
    return {"object": f"warehouse:{WAREHOUSE}", "name": None, "user": f"user:dex~{user}", "relation": relation, "granted": granted, "changed": True}


@pytest.mark.parametrize(
    ("caller", "door", "grantee", "relation", "holding", "answered", "after"),
    [
        pytest.param(ADMIN, "grant", GRANTEE, "writer", set(), _granted("writer", granted=True), {"writer"}, id="the-project-admin-grants-a-rung"),
        pytest.param(ADMIN, "revoke", GRANTEE, "writer", {"writer"}, _granted("writer", granted=False), set(), id="the-project-admin-revokes-a-rung"),
        pytest.param(ADMIN, "list", GRANTEE, "writer", {"writer"}, [f"dex~{ADMIN}", f"dex~{GRANTEE}"], {"writer"}, id="the-project-admin-lists-who-holds-what"),
        pytest.param(MEMBER, "grant", GRANTEE, "writer", set(), REFUSED, set(), id="a-project-member-is-refused-granting"),
        pytest.param(MEMBER, "revoke", GRANTEE, "writer", {"writer"}, REFUSED, {"writer"}, id="a-project-member-is-refused-revoking"),
        pytest.param(MEMBER, "list", GRANTEE, "writer", {"writer"}, REFUSED, {"writer"}, id="a-project-member-is-refused-the-listing"),
        pytest.param(ADMIN, "check", GRANTEE, "can_create_table", {"writer"}, True, {"writer"}, id="the-project-admin-checks-who-holds-an-action"),
        pytest.param(
            ADMIN,
            "graph",
            GRANTEE,
            "writer",
            {"writer"},
            [(f"user:dex~{GRANTEE}", "writer", f"warehouse:{WAREHOUSE}")],
            {"writer"},
            id="the-project-admin-draws-the-grants-around-it",
        ),
        pytest.param(MEMBER, "check", GRANTEE, "can_create_table", {"writer"}, REFUSED, {"writer"}, id="a-project-member-is-refused-the-check"),
        pytest.param(MEMBER, "graph", GRANTEE, "writer", {"writer"}, REFUSED, {"writer"}, id="a-project-member-is-refused-the-graph"),
        pytest.param(GRANTER, "grant", GRANTER, "reader", set(), REFUSED, set(), id="a-grant-may-not-raise-the-callers-own-access"),
        # alice owns the warehouse through her project, so the rung she grants herself is one she already holds.
        pytest.param(
            ADMIN,
            "grant",
            ADMIN,
            "reader",
            set(),
            _granted("reader", granted=True, user=ADMIN),
            {"reader"},
            id="a-rung-the-caller-holds-by-inheritance-is-theirs-to-store",
        ),
    ],
)
def test_a_rung_is_granted_revoked_and_listed_only_by_who_may_manage_its_grants(
    estate: Any, caller: str, door: str, grantee: str, relation: str, holding: set[str], answered: Answered, after: set[str]
) -> None:
    estate.store.write(*[(estate.person(grantee), held, f"warehouse:{WAREHOUSE}") for held in holding])
    body = {"user": estate.person(grantee), "relation": relation} if door not in ("list", "graph") else {}

    answer = estate.client.post(f"/management/v1/warehouse/{WAREHOUSE}/access/{door}", json=body, headers=estate.bearer(caller))

    assert (_answered(door, answer), _held(estate, grantee)) == (answered, after), answer.text
