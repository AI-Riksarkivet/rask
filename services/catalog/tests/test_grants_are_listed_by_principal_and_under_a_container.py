"""The grants inside a project, listed for one principal, and every grant under a warehouse or a namespace, in pages.

A project's admin asks what one principal holds in the project before removing them, and anyone asks what they hold
themself: `GET /management/v1/projects/{id}/grants` reads the principal's tuples and keeps those on the project, its
roles, its warehouses and every table and namespace named in them, each named as it is now. Asking about anyone else
needs `can_read_assignments` on the project, the rung its access listing asks, and shows the subject's grants only on
the objects whose assignments the caller may read, so the project's security admin, who reads none of its warehouses',
namespaces' or tables' assignments, is shown none of them; asking about oneself needs membership and shows the objects
the caller can see. The warehouse's and the namespace's rungs reach every object beneath them, so their listings judge
none again.
`GET /management/v1/warehouses/{id}/grants` and `GET /management/v1/namespace/{id}/grants` list every grant on the
container and beneath it, page by page, ending each page at an object's last grant.

The catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a store of the test's own.
"""

from typing import Any

import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from tests.governed_catalog import ROWS


PROJECT, WAREHOUSE = "acme", "wh-acme"
LAKE, DEEP, TABLE, DEEP_TABLE = "wh-acme$lake", "wh-acme$lake$deep", "wh-acme$lake$t", "wh-acme$lake$deep$u"
#: A namespace in the estate's own warehouse, which no project holds.
OUTSIDE = "lance_catalog$other"


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """acme, administered by alice and security-administered by sam, holding a warehouse with two namespaces and a table in each; bob a member of acme,
    a reader of `lake`, a writer of the deeper table and a reader of a namespace outside acme; carol a reader of `t`."""
    catalog = governed_catalog
    catalog.store.write((catalog.person("alice"), "admin", "estate:rask"))
    catalog.ok("/management/v1/projects", "alice", json={"id": PROJECT})
    catalog.store.write((catalog.person("sam"), "security_admin", f"project:{PROJECT}"))
    catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    catalog.store.write((f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"))
    for namespace in (LAKE, DEEP):
        catalog.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
    for table in (TABLE, DEEP_TABLE):
        catalog.ok(f"/v1/table/{table}/create", "alice", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
    assert catalog.create_in_the_estate("alice", "other").status_code == 200
    answered = catalog.client.put(f"/management/v1/projects/{PROJECT}/members", json={"user": "dex~bob", "relation": "member"}, headers=catalog.bearer("alice"))
    assert answered.status_code == 200, answered.text
    for door, user, relation in (
        (f"namespace/{LAKE}", "bob", "reader"),
        (f"table/{DEEP_TABLE}", "bob", "writer"),
        (f"namespace/{OUTSIDE}", "bob", "reader"),
        (f"table/{TABLE}", "carol", "reader"),
    ):
        catalog.ok(f"/management/v1/{door}/access/grant", "alice", json={"user": f"dex~{user}", "relation": relation})
    return catalog


#: What bob holds in acme, as the listing names it: (kind, name, relation), in object order.
_BOBS = {("project", PROJECT, "member"), ("namespace", LAKE, "reader"), ("table", DEEP_TABLE, "writer")}


@pytest.mark.parametrize(
    ("caller", "query", "status", "listed"),
    [
        pytest.param("alice", {"user": "dex~bob"}, 200, _BOBS, id="the-projects-admin-lists-what-bob-holds-in-it"),
        pytest.param("bob", {}, 200, _BOBS, id="bob-lists-his-own"),
        pytest.param("bob", {"user": "dex~bob", "kind": "table"}, 200, {("table", DEEP_TABLE, "writer")}, id="narrowed-to-a-kind"),
        pytest.param("bob", {"user": "dex~carol"}, 403, None, id="a-member-who-may-not-read-its-assignments-about-anyone-else"),
        pytest.param("sam", {"user": "dex~bob"}, 200, {("project", PROJECT, "member")}, id="a-security-admin-only-where-it-may-read-assignments"),
        pytest.param("sam", {"user": "dex~bob", "limit": "1"}, 200, {("project", PROJECT, "member")}, id="whose-page-tokens-name-only-what-it-is-shown"),
        pytest.param("carol", {}, 403, None, id="nor-a-non-member-about-herself"),
    ],
)
def test_a_projects_admin_lists_what_one_principal_holds_in_it_and_anyone_lists_their_own(
    estate: Any,  # noqa: ANN401 — the GovernedCatalog above
    caller: str,
    query: dict[str, str],
    status: int,
    listed: set[tuple[str, str, str]] | None,
) -> None:
    answered = estate.client.get(f"/management/v1/projects/{PROJECT}/grants", params=query, headers=estate.bearer(caller))
    pages, tokens = [answered], []
    while answered.status_code == 200 and (token := answered.json()["page_token"]) is not None:
        tokens.append(token)
        answered = estate.client.get(f"/management/v1/projects/{PROJECT}/grants", params={**query, "page_token": token}, headers=estate.bearer(caller))
        pages.append(answered)

    assert answered.status_code == status, answered.text
    if listed is None:
        assert answered.json()["code"] == 15
        return
    grants = [grant for page in pages for grant in page.json()["grants"]]
    assert {(grant["kind"], grant["name"], grant["relation"]) for grant in grants} == listed
    assert {grant["user"] for grant in grants} == {"user:dex~bob"}
    # A token names the last object a page served, never one the caller was not shown, and no page is empty.
    assert (set(tokens) - {grant["object"] for grant in grants}, [len(page.json()["grants"]) for page in pages if not page.json()["grants"]]) == (set(), [])


def _every_page(catalog: Any, door: str, **query: Any) -> list[tuple[str, str, str, str]]:  # noqa: ANN401 — the GovernedCatalog above
    """Every grant ``door`` lists to alice, read page by page, each page ending at an object's last grant."""
    listed: list[tuple[str, str, str, str]] = []
    paged: set[str] = set()
    token: str | None = None
    while True:
        answered = catalog.client.get(door, params={**query, **({"page_token": token} if token else {})}, headers=catalog.bearer("alice"))
        assert answered.status_code == 200, answered.text
        page = answered.json()
        listed += [(grant["kind"], grant["name"], grant["user"], grant["relation"]) for grant in page["grants"]]
        objects = {grant["object"] for grant in page["grants"]}
        assert not objects & paged, f"an object's grants were split across pages: {objects & paged}"
        paged |= objects
        if (token := page["page_token"]) is None:
            return listed


def test_every_grant_under_a_warehouse_or_a_namespace_is_listed_in_pages(estate: Any) -> None:  # noqa: ANN401 — the GovernedCatalog above
    warehouse_grants = f"/management/v1/warehouses/{WAREHOUSE}/grants"

    whole = _every_page(estate, warehouse_grants)
    paged = _every_page(estate, warehouse_grants, limit=1)
    beneath_lake = _every_page(estate, f"/management/v1/namespace/{DEEP}/grants")
    readers = _every_page(estate, warehouse_grants, relation="reader")
    carols = _every_page(estate, warehouse_grants, user="dex~carol")

    alice, bob, carol = (f"user:dex~{who}" for who in ("alice", "bob", "carol"))
    assert (sorted(paged), len(paged)) == (sorted(whole), len(whole))
    assert set(whole) == {
        ("namespace", LAKE, alice, "owner"),
        ("namespace", DEEP, alice, "owner"),
        ("table", TABLE, alice, "owner"),
        ("table", DEEP_TABLE, alice, "owner"),
        ("namespace", LAKE, bob, "reader"),
        ("table", DEEP_TABLE, bob, "writer"),
        ("table", TABLE, carol, "reader"),
    }
    assert set(beneath_lake) == {("namespace", DEEP, alice, "owner"), ("table", DEEP_TABLE, alice, "owner"), ("table", DEEP_TABLE, bob, "writer")}
    assert set(readers) == {("namespace", LAKE, bob, "reader"), ("table", TABLE, carol, "reader")}
    assert carols == [("table", TABLE, carol, "reader")]
