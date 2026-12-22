"""The estate admin's access doors take a table or namespace by name as well as by uuid.

Grants are held by uuid, so a name passed to OpenFGA as written would match no tuple, and a check would answer denied for
everybody.
"""

from typing import Any

import pytest

from lakehouse.governed import fga_ids


ACCESS = "/management/v1/access"
#: The Lance Namespace spec's codes for an absent table and an absent namespace.
TABLE_NOT_FOUND, NAMESPACE_NOT_FOUND = 4, 1


@pytest.fixture
def estate(governed_catalog: Any) -> Any:
    """root administers the estate, alice owns `lance_catalog$db` and its table `t`, and bob is granted `reader` on `t`."""
    catalog = governed_catalog
    catalog.store.write((fga_ids.user_object("dex~root"), "owner", "estate:rask"))
    assert catalog.create_in_the_estate("alice", "db").status_code == 200
    catalog.create_table("alice", "lance_catalog$db$t")
    catalog.ok(f"{ACCESS}/tuples", "root", json={"user": catalog.person("bob"), "relation": "reader", "object": "table:lance_catalog$db$t"})
    return catalog


def _asking(door: str, obj: str, catalog: Any) -> dict[str, Any]:
    """The body `door` takes to ask whether bob sees `obj`. For simulate, whether carol would once granted `reader`."""
    match door:
        case "check":
            return {"user": catalog.person("bob"), "relation": "can_get_metadata", "object": obj}
        case "list-users":
            return {"relation": "can_get_metadata", "object": obj}
        case "expand":
            return {"relation": "can_get_metadata", "object": obj, "depth": 3}
        case _:
            carol = catalog.person("carol")
            return {"user": carol, "relation": "can_get_metadata", "object": obj, "hypothetical": [{"user": carol, "relation": "reader", "object": obj}]}


@pytest.mark.parametrize("door", ["check", "list-users", "expand", "simulate"])
@pytest.mark.parametrize(
    ("kind", "name", "absent", "code"),
    [
        pytest.param("table", "lance_catalog$db$t", "lance_catalog$db$gone", TABLE_NOT_FOUND, id="table"),
        pytest.param("namespace", "lance_catalog$db", "lance_catalog$gone", NAMESPACE_NOT_FOUND, id="namespace"),
    ],
)
def test_a_door_answers_an_object_by_name_as_it_answers_it_by_uuid(estate: Any, door: str, kind: str, name: str, absent: str, code: int) -> None:
    uuid_object = f"{kind}:{estate.uuid(kind, name, 'alice')}"

    by_name = estate.ok(f"{ACCESS}/{door}", "root", json=_asking(door, f"{kind}:{name}", estate))

    assert by_name == estate.ok(f"{ACCESS}/{door}", "root", json=_asking(door, uuid_object, estate))
    named = by_name["checked"] if door in ("check", "simulate") else by_name
    assert (named["object"], named["name"]) == (uuid_object, name)
    assert by_name.get("allowed", by_name.get("tree") or by_name.get("users")), f"{door} answered nothing on an object bob sees"
    refused = estate.client.post(f"{ACCESS}/{door}", json=_asking(door, f"{kind}:{absent}", estate), headers=estate.bearer("root"))
    assert (refused.status_code, refused.json()["code"]) == (404, code)
    # alice owns the objects asked about and holds nothing on the estate.
    kept_out = estate.client.post(f"{ACCESS}/{door}", json=_asking(door, uuid_object, estate), headers=estate.bearer("alice"))
    assert (kept_out.status_code, kept_out.json()["detail"]) == (403, "can_administer_authz required on estate:rask")


def test_a_door_refuses_a_warehouse_named_as_a_namespace(estate: Any) -> None:
    """A name of one segment is a warehouse and is asked about under that type."""
    refused = estate.client.post(f"{ACCESS}/check", json=_asking("check", "namespace:lance_catalog", estate), headers=estate.bearer("root"))

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (400, "application/problem+json", 13), refused.text
