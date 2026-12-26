"""The grants one principal holds in a project, and every grant under a warehouse or a namespace.

Asking about somebody else needs `can_read_assignments` on the project, and shows only objects whose assignments the
caller may read. Asking about oneself needs sight of the project.
"""

import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed.audit import AUDIT_LOGGER
from tests.governed_catalog import ROWS


PROJECT, WAREHOUSE = "acme", "wh-acme"
LAKE, DEEP, TABLE, DEEP_TABLE = "wh-acme$lake", "wh-acme$lake$deep", "wh-acme$lake$t", "wh-acme$lake$deep$u"
#: A namespace in the estate's own warehouse, which no project holds.
OUTSIDE = "lance_catalog$other"


@pytest.fixture
def recoverable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A grace period, so a drop keeps its object in the trash. Request it before `estate`, whose catalog reads it."""
    monkeypatch.setenv("LANCE_TRASH_GRACE_DAYS", "7")


@pytest.fixture
def estate(governed_catalog: Any) -> Any:  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    """acme, with alice its admin and sam its security admin, and a warehouse of two namespaces with a table in each.

    bob is a member of acme, reads `lake`, writes the deeper table and reads a namespace outside acme. carol reads `t`.
    """
    catalog = governed_catalog
    catalog.store.write((catalog.person("alice"), "admin", "estate:rask"))
    catalog.ok("/management/v1/projects", "alice", json={"id": PROJECT})
    catalog.store.write((catalog.person("sam"), "security_admin", f"project:{PROJECT}"))
    catalog.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    catalog.store.write((f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"), (f"warehouse:{WAREHOUSE}", "child", f"project:{PROJECT}"))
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


_IN_PROJECT, _IN_WAREHOUSE, _IN_LAKE = f"projects/{PROJECT}", f"warehouses/{WAREHOUSE}", f"namespace/{LAKE}"


@pytest.mark.parametrize(
    ("listing", "caller", "query", "status", "listed"),
    [
        pytest.param(_IN_PROJECT, "alice", {"user": "dex~bob"}, 200, _BOBS, id="the-projects-admin-lists-what-bob-holds-in-it"),
        pytest.param(_IN_PROJECT, "bob", {}, 200, _BOBS, id="bob-lists-his-own"),
        pytest.param(_IN_PROJECT, "bob", {"user": "dex~bob", "kind": "table"}, 200, {("table", DEEP_TABLE, "writer")}, id="narrowed-to-a-kind"),
        pytest.param(_IN_PROJECT, "bob", {"relation": "member"}, 200, {("project", PROJECT, "member")}, id="narrowed-to-a-relation-only-a-project-grants"),
        pytest.param(_IN_PROJECT, "bob", {"user": "dex~carol"}, 403, None, id="a-member-who-may-not-read-its-assignments-about-anyone-else"),
        pytest.param(_IN_PROJECT, "sam", {"user": "dex~bob"}, 200, {("project", PROJECT, "member")}, id="a-security-admin-only-where-it-may-read-assignments"),
        pytest.param(
            _IN_PROJECT, "sam", {"user": "dex~bob", "limit": "1"}, 200, {("project", PROJECT, "member")}, id="whose-page-tokens-name-only-what-it-is-shown"
        ),
        pytest.param(_IN_PROJECT, "mallory", {}, 403, None, id="nor-somebody-who-sees-nothing-in-it-about-themselves"),
        pytest.param(_IN_PROJECT, "bob", {"relation": "reeder"}, 400, None, id="a-relation-the-model-lacks-is-no-empty-list"),
        pytest.param(_IN_PROJECT, "bob", {"relation": "reader", "kind": "role"}, 400, None, id="nor-is-one-the-kind-lacks"),
        pytest.param(_IN_PROJECT, "bob", {"relation": "parent"}, 400, None, id="nor-is-one-that-is-no-grant"),
        pytest.param(_IN_WAREHOUSE, "alice", {"relation": "member"}, 400, None, id="nor-is-one-nothing-in-a-warehouse-grants"),
        pytest.param(_IN_LAKE, "alice", {"relation": "member"}, 400, None, id="nor-is-one-nothing-in-a-namespace-grants"),
        pytest.param(_IN_LAKE, "alice", {"relation": "member", "kind": "project"}, 400, None, id="nor-is-one-of-a-kind-no-namespace-holds"),
    ],
)
def test_a_projects_admin_lists_what_one_principal_holds_in_it_and_anyone_lists_their_own(
    estate: Any,  # noqa: ANN401 — the GovernedCatalog above
    listing: str,
    caller: str,
    query: dict[str, str],
    status: int,
    listed: set[tuple[str, str, str]] | None,
) -> None:
    door = f"/management/v1/{listing}/grants"
    answered = estate.client.get(door, params=query, headers=estate.bearer(caller))
    pages, tokens = [answered], []
    while answered.status_code == 200 and (token := answered.json()["page_token"]) is not None:
        tokens.append(token)
        answered = estate.client.get(door, params={**query, "page_token": token}, headers=estate.bearer(caller))
        pages.append(answered)

    assert answered.status_code == status, answered.text
    if listed is None:
        assert answered.json()["code"] == {403: 15, 400: 13}[status]
        return
    grants = [grant for page in pages for grant in page.json()["grants"]]
    assert {(grant["kind"], grant["name"], grant["relation"]) for grant in grants} == listed
    assert {grant["user"] for grant in grants} == {"user:dex~bob"}
    # A token must not name an object the caller was not shown.
    assert (set(tokens) - {grant["object"] for grant in grants}, [len(page.json()["grants"]) for page in pages if not page.json()["grants"]]) == (set(), [])


def _every_page(catalog: Any, door: str, **query: Any) -> list[tuple[str, str, str, str]]:  # noqa: ANN401 — the GovernedCatalog above
    """Every grant `door` lists to alice, read page by page. A page never splits an object's grants."""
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
    """The deeper namespace is under managed access, a switch stored as tuples naming everyone, which no list shows as a grant."""
    warehouse_grants = f"/management/v1/warehouses/{WAREHOUSE}/grants"
    estate.ok(f"/management/v1/namespace/{DEEP}/managed-access/set", "alice", json={"enabled": True})

    whole = _every_page(estate, warehouse_grants)
    paged = _every_page(estate, warehouse_grants, limit=1)
    beneath_lake = _every_page(estate, f"/management/v1/namespace/{DEEP}/grants")
    readers = _every_page(estate, warehouse_grants, relation="reader")
    carols = _every_page(estate, warehouse_grants, user="dex~carol")
    drawn = estate.ok(f"/management/v1/namespace/{DEEP}/access/graph", "alice", json={})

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
    assert sorted(edge["relation"] for edge in drawn["edges"]) == ["owner", "parent"], drawn


def test_a_namespaces_grants_leave_out_a_sibling_whose_name_begins_or_matches_as_its_own(estate: Any) -> None:  # noqa: ANN401 — the GovernedCatalog above
    """`_` matches any character in SQL's `LIKE`, and is a character of its own in a name."""
    asked = f"{LAKE}$q_1"
    for namespace in (asked, f"{asked}0", f"{LAKE}$qx1"):
        estate.ok(f"/v1/namespace/{namespace}/create", "alice", json={})
        estate.create_table("alice", f"{namespace}$t")

    listed = _every_page(estate, f"/management/v1/namespace/{asked}/grants")

    assert {name for _, name, _, _ in listed} == {asked, f"{asked}$t"}


def test_every_list_of_direct_grants_says_since_when_each_stands(estate: Any) -> None:  # noqa: ANN401 — the GovernedCatalog above
    """erin is granted two rungs between two readings of the clock. The times are OpenFGA's own, on the same host."""
    table, project = f"table:{estate.uuid('table', TABLE, 'alice')}", "/management/v1/projects/acme"
    began = datetime.now(UTC)
    estate.ok(f"/management/v1/table/{TABLE}/access/grant", "alice", json={"user": "dex~erin", "relation": "reader"})
    headers = estate.bearer("alice")
    estate.client.put(f"{project}/members", json={"user": "dex~erin", "relation": "member"}, headers=headers).raise_for_status()
    ended = datetime.now(UTC)

    beneath = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}/grants", params={"user": "dex~erin"}, headers=headers).json()
    listed = {
        "a warehouse's grants": beneath["grants"],
        "a table's graph": estate.ok(f"/management/v1/table/{TABLE}/access/graph", "alice", json={})["edges"],
        "a project's members": estate.client.get(f"{project}/members", headers=headers).json()["members"],
        "the tuple browser": estate.client.get("/management/v1/access/tuples", params={"object": table}, headers=headers).json()["tuples"],
    }

    erins = {where: [grant["since"] for grant in grants if "user:dex~erin" in grant.values()] for where, grants in listed.items()}
    undated = {where: times for where, times in erins.items() if len(times) != 1 or times[0] is None}
    assert undated == {}
    assert [where for where, (at,) in erins.items() if not began <= datetime.fromisoformat(at) <= ended] == [], (began, erins, ended)


def test_a_grant_held_in_a_time_box_is_listed_with_when_it_ends(estate: Any) -> None:  # noqa: ANN401 — the GovernedCatalog above
    """carol holds her rung for good, dave for a window, and erin past the last year a date can name."""
    table = f"table:{estate.uuid('table', TABLE, 'alice')}"
    for who, granted, duration in (("dave", "2026-01-01T00:00:00+02:00", "1h1.5m"), ("erin", "9999-12-31T23:59:59Z", "1h")):
        box = {"name": "non_expired_grant", "context": {"grant_time": granted, "grant_duration": duration}}
        estate.ok("/management/v1/access/tuples", "alice", json={"user": f"dex~{who}", "relation": "reader", "object": table, "condition": box})

    listed = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}/grants", params={"relation": "reader", "kind": "table"}, headers=estate.bearer("alice"))

    assert listed.status_code == 200, listed.text
    assert {grant["user"]: grant.get("expires_at", "absent") for grant in listed.json()["grants"]} == {
        "user:dex~carol": None,
        "user:dex~dave": "2025-12-31T23:01:30Z",
        "user:dex~erin": "9999-12-31T23:59:59.999999Z",
    }


@pytest.mark.parametrize(
    ("kind", "name", "refused"),
    [pytest.param("table", TABLE, 403, id="a-table"), pytest.param("namespace", DEEP, 404, id="a-namespace-its-cascade-dropped")],
)
def test_a_dropped_objects_grants_are_listed_as_trashed_and_one_revoked_by_name_does_not_come_back(
    recoverable: None,
    estate: Any,  # noqa: ANN401 — the GovernedCatalog above
    caplog: pytest.LogCaptureFixture,
    kind: str,
    name: str,
    refused: int,
) -> None:
    """An undrop brings an object's grants back, so a revoke must reach them while it is in the trash.

    Where several dropped objects held one name, the revoke names the one by `?uuid=`, and a read of their tasks lists
    those its caller holds a grant on. It is recorded as refused only for a caller who holds one on none of them.
    """
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    def make() -> str:
        if kind == "table":
            estate.create_table("alice", name)
        else:
            estate.ok(f"/v1/namespace/{name}/create", "alice", json={})
        return estate.uuid(kind, name, "alice")

    def drop() -> None:
        estate.ok(f"/v1/{kind}/{name}/drop", "alice", json={} if kind == "table" else {"behavior": "Cascade"})

    def tasks(reader: str) -> tuple[int, list[str], list[dict[str, str]]]:
        """The answer's status, which of `first` and `second` it names, and what each authorization record names."""
        caplog.clear()
        answer = estate.client.get(f"{door}/tasks", headers=estate.bearer(reader))
        trail = [{key.removeprefix("audit."): value for key, value in r.__dict__.items()} for r in caplog.records if r.name == AUDIT_LOGGER]
        named = ("outcome", "resource", "relation", "any_of", kind)
        recorded = [{key: record[key] for key in named if key in record} for record in trail if record["action"] == "authz"]
        return answer.status_code, [uuid for uuid in (first, second) if uuid in answer.text], recorded

    door, carols = f"/management/v1/{kind}/{name}", {"user": "dex~carol", "relation": "reader"}
    estate.ok(f"{door}/access/grant", "alice", json=carols)
    first = estate.uuid(kind, name, "carol")
    drop()

    for listing in (f"projects/{PROJECT}", f"warehouses/{WAREHOUSE}", f"namespace/{LAKE}"):
        answered = estate.client.get(f"/management/v1/{listing}/grants", params={"user": "dex~carol", "kind": kind}, headers=estate.bearer("alice"))
        listed = [grant for grant in answered.json()["grants"] if grant["object"] == f"{kind}:{first}"]
        assert [(grant["name"], (grant.get("trashed") or {}).get("uuid")) for grant in listed] == [(name, first)], f"{listing}: {answered.text}"
        assert listed[0]["trashed"]["expires_at"], answered.text

    second = make()
    assert estate.ok(f"{door}/access/revoke", "alice", json=carols)["changed"] is False, "the revoke left the object that stands"
    carol_reads_the_first = (200, [first], [{"outcome": "allow", "resource": f"{kind}:{first}", "relation": "can_get_metadata", kind: name}])
    assert tasks("carol") == carol_reads_the_first, "beside the one that stands, which she may not see"
    drop()
    assert tasks("carol") == carol_reads_the_first, "beside another dropped one"
    either = ",".join(f"can_get_metadata@{kind}:{uuid}" for uuid in sorted((first, second)))
    assert tasks("dave") == (403, [], [{"outcome": "deny", "resource": f"{kind}:{name}", "any_of": either, kind: name}])
    asked = estate.client.post(f"{door}/access/revoke", json=carols, headers=estate.bearer("alice"))
    assert (asked.status_code, first in asked.text, second in asked.text) == (409, True, True), asked.text
    taken = estate.ok(f"{door}/access/revoke", "alice", params={"uuid": first}, json=carols)
    assert (taken["object"], taken["changed"]) == (f"{kind}:{first}", True)
    estate.ok(f"{door}/undrop", "alice", params={"uuid": first})

    read = estate.client.post(f"/v1/{kind}/{name}/describe", json={}, headers=estate.bearer("carol"))
    assert (estate.uuid(kind, name, "alice"), read.status_code) == (first, refused), read.text


def test_a_namespace_made_under_a_dropped_ones_name_lists_none_of_the_dropped_ones_grants(recoverable: None, estate: Any) -> None:  # noqa: ANN401
    """dave owns the namespace that holds the name now, which gives him no sight of what was dropped under it before."""
    estate.ok(f"/v1/namespace/{LAKE}/drop", "alice", json={"behavior": "Cascade"})
    with estate.holding((estate.person("dave"), "creator", f"warehouse:{WAREHOUSE}")):
        estate.ok(f"/v1/namespace/{LAKE}/create", "dave", json={})
    estate.create_table("dave", TABLE)
    his = estate.uuid("table", TABLE, "dave")
    estate.ok(f"/v1/table/{TABLE}/drop", "dave", json={})

    answered = estate.client.get(f"/management/v1/namespace/{LAKE}/grants", headers=estate.bearer("dave"))

    listed = {(grant["object"], grant["user"]) for grant in answered.json()["grants"] if grant["kind"] == "table"}
    assert listed == {(f"table:{his}", estate.person("dave"))}, answered.text
