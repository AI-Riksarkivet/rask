"""The access doors answer a role as each of its assignees is answered.

Every door checks the person, never the role. A question about ``role:<id>#assignee`` is asked as one member of it holding
nothing else, so under managed access, stored as ``user:*``, which a userset never meets, a role that owns a table holds
no grant authority its assignee lacks, at the table's ``access/check`` and at each of the estate admin's doors that
answers whether a subject holds a relation.
"""

from collections.abc import Callable
from typing import Any

import pytest


_TABLE = "lance_catalog$db$t"
_ROLE = "role:stewards#assignee"
_ADMIN = "/management/v1/access"

#: Whether ``subject`` holds ``relation`` on the table ``obj``, as one door answers it.
type _Door = Callable[[Any, str, str, str], bool]


def _table_check(catalog: Any, subject: str, relation: str, obj: str) -> bool:  # noqa: ANN401 — the conftest's GovernedCatalog
    del obj
    return catalog.ok(f"/management/v1/table/{_TABLE}/access/check", "alice", json={"user": subject, "relation": relation})["allowed"]


def _admin_check(catalog: Any, subject: str, relation: str, obj: str) -> bool:  # noqa: ANN401 — the conftest's GovernedCatalog
    return catalog.ok(f"{_ADMIN}/check", "root", json={"user": subject, "relation": relation, "object": obj})["allowed"]


def _admin_simulate(catalog: Any, subject: str, relation: str, obj: str) -> bool:  # noqa: ANN401 — the conftest's GovernedCatalog
    # A reader grant to someone else on the table: the allowed check carries the hypothetical beside the member's tuple,
    # and it moves no verdict about the subject.
    bystander = {"user": catalog.person("bea"), "relation": "reader", "object": obj}
    answer = catalog.ok(f"{_ADMIN}/simulate", "root", json={"user": subject, "relation": relation, "object": obj, "hypothetical": [bystander]})
    assert answer["allowed"] == answer["baseline"]
    return answer["allowed"]


def _admin_list_objects(catalog: Any, subject: str, relation: str, obj: str) -> bool:  # noqa: ANN401 — the conftest's GovernedCatalog
    return obj in catalog.ok(f"{_ADMIN}/list-objects", "root", json={"user": subject, "relation": relation, "type": "table"})["objects"]


def _admin_list_users(catalog: Any, subject: str, relation: str, obj: str) -> bool:  # noqa: ANN401 — the conftest's GovernedCatalog
    kind = {"user_type": "role", "user_relation": "assignee"} if "#" in subject else {"user_type": "user"}
    listed = catalog.ok(f"{_ADMIN}/list-users", "root", json={"object": obj, "relation": relation, **kind})["users"]
    return (subject if "#" in subject else catalog.person(subject.removeprefix("dex~"))) in listed


_DOORS = [
    pytest.param(_table_check, id="table-access-check"),
    pytest.param(_admin_check, id="admin-check"),
    pytest.param(_admin_simulate, id="admin-simulate"),
    pytest.param(_admin_list_objects, id="admin-list-objects"),
    pytest.param(_admin_list_users, id="admin-list-users"),
]


@pytest.mark.parametrize("door", _DOORS)
def test_under_managed_access_a_role_holds_no_grant_authority_its_assignee_lacks(administered: Any, door: _Door) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its emitter double
    catalog, _ = administered
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", _TABLE)
    table = f"table:{catalog.uuid('table', _TABLE, 'alice')}"
    catalog.store.write((_ROLE, "owner", table), (catalog.person("rita"), "assignee", "role:stewards"))
    catalog.ok("/management/v1/namespace/lance_catalog$db/managed-access/set", "alice", json={"enabled": True})

    def answered(subject: str) -> dict[str, bool]:
        return {relation: door(catalog, subject, relation, table) for relation in ("can_grant_reader", "can_move", "can_get_metadata")}

    assert answered(_ROLE) == answered("dex~rita") == {"can_grant_reader": False, "can_move": False, "can_get_metadata": True}


@pytest.mark.parametrize(
    ("path", "caller", "body"),
    [
        pytest.param(
            f"/management/v1/table/{_TABLE}/access/check",
            "alice",
            {"user": "project:p1#can_administer", "relation": "can_get_metadata"},
            id="table-access-check",
        ),
        pytest.param(f"{_ADMIN}/check", "root", {"user": "project:p1#can_administer", "relation": "can_get_metadata", "object": "TABLE"}, id="admin-check"),
        pytest.param(
            f"{_ADMIN}/simulate", "root", {"user": "project:p1#can_administer", "relation": "can_get_metadata", "object": "TABLE"}, id="admin-simulate"
        ),
        pytest.param(
            f"{_ADMIN}/list-objects", "root", {"user": "project:p1#can_administer", "relation": "can_get_metadata", "type": "table"}, id="admin-list-objects"
        ),
        pytest.param(
            f"{_ADMIN}/list-users",
            "root",
            {"object": "TABLE", "relation": "can_get_metadata", "user_type": "project", "user_relation": "can_administer"},
            id="admin-list-users",
        ),
    ],
)
def test_a_userset_whose_relation_takes_no_user_is_refused(administered: Any, path: str, caller: str, body: dict[str, str]) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its emitter double
    """``can_administer`` on a project is derived and takes no user, so the userset has no member to ask about."""
    catalog, _ = administered
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", _TABLE)
    table = f"table:{catalog.uuid('table', _TABLE, 'alice')}"

    refused = catalog.client.post(path, json={key: table if value == "TABLE" else value for key, value in body.items()}, headers=catalog.bearer(caller))

    assert refused.status_code == 400, refused.text
    assert "takes no user" in refused.text
