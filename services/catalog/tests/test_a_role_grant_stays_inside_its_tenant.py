"""A role from one tenant cannot be granted a rung on another tenant's namespace or warehouse, or on one no tenant owns.

OpenFGA would accept the tuple, so the refusal is the door's, which reads the role's `project` edge. A role without that
edge belongs to the whole estate and is granted anywhere. A rung only a user may hold is refused as a malformed request.

The estate admin's tuple editor, which writes past the other doors' rules, keeps this one: a project's managers fill its
roles, so a tuple outside the project would let them hand out rights they do not have. It also keeps the bound on nested
roles, and writes nothing on a project or warehouse that is being deleted.
"""

from typing import Any, Final
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from catalog.services.project_admins import MAX_ROLE_CHAIN
from tests.postgres_server import PostgresDatabase


TUPLES: Final = "/management/v1/access/tuples"

#: Each target's grant door and the door dave reads it through: a namespace's describe, any other's own self-view.
DOORS: Final = frozendict(
    {
        "classification": ("/management/v1/classification/pii/access/grant", "/management/v1/classification/pii/access/my-permissions"),
        "namespace": ("/management/v1/namespace/{name}/access/grant", "/v1/namespace/{name}/describe"),
        "warehouse": ("/management/v1/warehouse/house/access/grant", "/management/v1/warehouse/house/access/my-permissions"),
    }
)


@pytest.mark.parametrize(
    ("target", "role_project", "tenant", "relation", "granted", "dave_reads", "named"),
    [
        pytest.param("namespace", "acme", "beta", "reader", 400, 403, ("acme", "beta"), id="a-role-owned-by-another-project-is-refused"),
        pytest.param("namespace", "beta", "beta", "reader", 200, 200, (), id="a-role-owned-by-the-same-project-is-granted"),
        pytest.param("namespace", None, "beta", "reader", 200, 200, (), id="an-estate-wide-role-carrying-no-project-is-granted"),
        pytest.param("namespace", "acme", None, "reader", 400, 403, ("acme", "lance_catalog"), id="a-namespace-belonging-to-no-project-is-refused"),
        # A warehouse's own record names its tenant.
        pytest.param("warehouse", "acme", "beta", "reader", 400, 403, ("acme", "beta"), id="a-role-owned-by-another-project-is-refused-on-a-warehouse"),
        pytest.param("warehouse", "beta", "beta", "reader", 200, 200, (), id="a-role-owned-by-the-warehouses-project-is-granted"),
        # A label belongs to no project, and its curator decides who applies it.
        pytest.param("classification", "acme", None, "apply", 200, 200, (), id="a-projects-role-is-let-apply-a-classification-by-its-curator"),
        pytest.param(
            "warehouse",
            "beta",
            "beta",
            "decider",
            400,
            403,
            ("decider", "role:analyst#assignee"),
            id="a-rung-the-model-holds-for-users-alone-is-refused-to-a-role",
        ),
    ],
)
def test_a_role_is_granted_only_inside_its_own_tenant(
    governed_catalog: Any,  # noqa: ANN401 — the catalog conftest's GovernedCatalog
    target: str,
    role_project: str | None,
    tenant: str | None,
    relation: str,
    granted: int,
    dave_reads: int,
    named: tuple[str, ...],
) -> None:
    catalog, alice = governed_catalog, governed_catalog.bearer("alice")
    name = "house$bronze" if tenant is not None else "lance_catalog$bronze"
    if tenant is not None:
        catalog.serve_warehouse({"id": "house", "project": tenant})
        catalog.store.write((catalog.person("alice"), "admin", f"project:{tenant}"), (f"project:{tenant}", "project", "warehouse:house"))
    if target == "namespace":
        created = (
            catalog.client.post(f"/v1/namespace/{name}/create", json={}, headers=alice)
            if tenant is not None
            else catalog.create_in_the_estate("alice", "bronze")
        )
        assert created.status_code == 200, created.text
    catalog.store.write(
        (catalog.person("dave"), "assignee", "role:analyst"),
        (catalog.person("alice"), "curator", "classification:pii"),
        *([(f"project:{role_project}", "project", "role:analyst")] if role_project is not None else []),
    )
    grant_door, read_door = (door.format(name=name) for door in DOORS[target])

    grant = catalog.client.post(grant_door, json={"user": "role:analyst#assignee", "relation": relation}, headers=alice)

    assert grant.status_code == granted, grant.text
    if granted == 400:
        assert (grant.headers["content-type"], grant.json()["code"]) == ("application/problem+json", 13), grant.text
        assert all(word in grant.json()["error"] for word in named), f"the refusal does not name {named}: {grant.text}"
    read = catalog.client.post(read_door, json={}, headers=catalog.bearer("dave"))
    assert read.status_code == dave_reads, read.text


@pytest.fixture
def tenants(administered: tuple[Any, Any]) -> tuple[Any, dict[str, str]]:
    """Two projects made through the doors, and what a tuple may name of them.

    Alice administers acme and grace is its security admin; gina administers globex. Each project has a warehouse
    `<project>-wh` with a table and a role `<project>`, and acme's role takes in the assignees of its role `inner`.
    """
    catalog, _ = administered

    def ask(method: str, path: str, user: str, body: dict[str, str]) -> dict[str, Any]:
        answer = catalog.client.request(method, f"/management/v1/{path}", json=body, headers=catalog.bearer(user))
        assert answer.is_success, f"{path}: {answer.status_code} {answer.text}"
        return answer.json()

    names: dict[str, str] = {}
    for project, admin in (("acme", "alice"), ("globex", "gina")):
        ask("POST", "projects", "root", {"id": project})
        ask("PUT", f"projects/{project}/members", "root", {"user": f"dex~{admin}", "relation": "admin"})
        ask("POST", "warehouses", admin, {"id": f"{project}-wh", "project": project, "bucket": f"{project}-{uuid4().hex}"})
        catalog.ok(f"/v1/namespace/{project}-wh$bronze/create", admin, json={})
        catalog.create_table(admin, f"{project}-wh$bronze$pages")
        names[f"{project}-namespace"] = catalog.uuid("namespace", f"{project}-wh$bronze", admin)
        names[f"{project}-table"] = catalog.uuid("table", f"{project}-wh$bronze$pages", admin)
        names[project] = ask("POST", f"projects/{project}/roles", admin, {"name": project})["id"]
    names["inner"] = ask("POST", "projects/acme/roles", "alice", {"name": "inner"})["id"]
    ask("PUT", f"projects/acme/roles/{names['acme']}/assignees", "alice", {"user": f"role:{names['inner']}#assignee"})
    ask("POST", "projects/acme/access/grant", "alice", {"user": "dex~grace", "relation": "security_admin"})
    return catalog, names


@pytest.mark.parametrize("filled", ["acme", "inner"], ids=["directly", "through-a-nested-role"])
@pytest.mark.parametrize("manager", ["alice", "grace"], ids=["the-admin", "the-security-admin"])
def test_a_projects_managers_hand_nobody_the_estate(tenants: tuple[Any, dict[str, str]], manager: str, filled: str) -> None:
    catalog, names = tenants

    grant = catalog.client.post(
        TUPLES, json={"user": f"role:{names['acme']}#assignee", "relation": "owner", "object": "estate:rask"}, headers=catalog.bearer("root")
    )
    added = catalog.client.put(f"/management/v1/projects/acme/roles/{names[filled]}/assignees", json={"user": "dex~mallory"}, headers=catalog.bearer(manager))

    assert added.status_code == 200, added.text
    read = catalog.client.get(TUPLES, headers=catalog.bearer("mallory"))
    assert (read.status_code, grant.status_code) == (403, 400), f"{read.text}\n{grant.text}"


@pytest.mark.parametrize(
    ("user", "relation", "target", "status"),
    [
        pytest.param("role:{acme}#assignee", "reader", "warehouse:globex-wh", 400, id="on-another-projects-warehouse"),
        pytest.param("role:{acme}#assignee", "member", "project:globex", 400, id="on-another-project"),
        pytest.param("role:{acme}#assignee", "reader", "table:globex-wh$bronze$pages", 400, id="on-another-projects-table-by-name"),
        pytest.param("role:{acme}#assignee", "reader", "table:{globex-table}", 400, id="on-another-projects-table-by-uuid"),
        pytest.param("role:{acme}#assignee", "reader", "namespace:{globex-namespace}", 400, id="on-another-projects-namespace-by-uuid"),
        pytest.param("role:{acme}#assignee", "reader", "warehouse:lance_catalog", 400, id="on-the-estates-own-warehouse"),
        pytest.param("role:{acme}#assignee", "curator", "classification:pii", 400, id="on-a-classification"),
        pytest.param("role:{acme}#assignee", "assignee", "role:{globex}", 400, id="nested-in-another-projects-role"),
        pytest.param("role:{acme}#assignee", "assignee", "role:auditors", 400, id="nested-in-an-estate-wide-role"),
        pytest.param("project:globex", "project", "role:{acme}", 400, id="a-role-given-to-another-project"),
        pytest.param("project:globex", "project", "warehouse:acme-wh", 400, id="a-warehouse-given-to-another-project"),
        pytest.param("warehouse:acme-wh", "child", "project:globex", 400, id="another-project-naming-a-warehouse"),
        pytest.param("project:acme", "project", "role:auditors", 400, id="an-estate-wide-role-given-to-a-project"),
        pytest.param("role:{acme}#assignee", "reader", "table:{acme-table}", 200, id="on-its-own-projects-table"),
        pytest.param("role:{acme}#assignee", "reader", "namespace:{acme-namespace}", 200, id="on-its-own-projects-namespace"),
        pytest.param("role:auditors#assignee", "reader", "warehouse:globex-wh", 200, id="an-estate-wide-role-anywhere"),
        pytest.param("role:auditors#assignee", "assignee", "role:{acme}", 200, id="an-estate-wide-role-in-a-projects-role"),
        pytest.param("project:acme", "project", "role:{acme}", 200, id="the-edge-its-row-names"),
        pytest.param("dex~zed", "reader", "table:{unknown}", 404, id="no-such-table"),
        pytest.param("dex~zed", "reader", "namespace:{unknown}", 404, id="no-such-namespace"),
        pytest.param("dex~zed", "reader", "warehouse:ghost", 404, id="no-such-warehouse"),
        pytest.param("dex~zed", "member", "project:ghost", 404, id="no-such-project"),
        pytest.param("dex~zed", "assignee", "role:{unknown}", 404, id="no-such-role"),
        pytest.param("dex~zed", "admin", "estate:other", 400, id="no-such-estate"),
        pytest.param("dex~zed", "reader", "warehouse:lance_catalog", 200, id="the-estates-own-warehouse-stands"),
    ],
)
def test_the_tuple_editor_writes_no_role_outside_its_project_and_nothing_on_what_does_not_exist(
    tenants: tuple[Any, dict[str, str]], user: str, relation: str, target: str, status: int
) -> None:
    catalog, names = tenants
    known = {**names, "unknown": str(uuid4())}
    body = {"user": user.format_map(known), "relation": relation, "object": target.format_map(known)}
    before = catalog.store.tuples()

    write = catalog.client.post(TUPLES, json=body, headers=catalog.bearer("root"))

    assert write.status_code == status, write.text
    if status == 200:
        return
    assert write.json()["code"] == {400: 13, 404: 4 if target.startswith("table:") else 1}[status], write.text
    assert ("POST /management/v1/classification/{id}/access/grant" in write.json()["error"]) is target.startswith("classification:"), write.text
    assert catalog.store.tuples() == before
    if "$" in target:
        return
    # A tuple the editor refuses may stand already, and is still taken away.
    stored = (body["user"].replace("dex~zed", catalog.person("zed")), relation, body["object"])
    catalog.store.write(stored)
    assert catalog.client.request("DELETE", TUPLES, json=body, headers=catalog.bearer("root")).status_code == 200
    assert stored not in catalog.store.tuples()


@pytest.mark.parametrize(
    ("nested", "holder"),
    [
        pytest.param("role:alone", "role:alone", id="a-role-in-itself"),
        pytest.param("role:n1", "role:n0", id="one-role-past-the-bound"),
    ],
)
def test_the_tuple_editor_nests_no_role_deeper_than_a_permission_check_follows(administered: tuple[Any, Any], nested: str, holder: str) -> None:
    catalog, _ = administered
    root = catalog.bearer("root")
    # n1 to n10, each in the one before it, the last of them nested through the door.
    *links, last = [(f"role:n{depth + 1}#assignee", "assignee", f"role:n{depth}") for depth in range(1, MAX_ROLE_CHAIN)]
    catalog.store.write(*links)
    longest = catalog.client.post(TUPLES, json=dict(zip(("user", "relation", "object"), last, strict=True)), headers=root)
    assert longest.status_code == 200, longest.text
    before = catalog.store.tuples()

    write = catalog.client.post(TUPLES, json={"user": f"{nested}#assignee", "relation": "assignee", "object": holder}, headers=root)

    assert (write.status_code, write.json().get("code")) == (400, 13), write.text
    assert f"a chain of more than {MAX_ROLE_CHAIN} roles" in write.json()["error"], write.text
    assert catalog.store.tuples() == before


@pytest.mark.parametrize(
    ("table", "object_id", "relation", "target"),
    [
        pytest.param("projects", "acme", "member", "project:acme", id="project"),
        pytest.param("warehouses", "acme-wh", "reader", "warehouse:acme-wh", id="warehouse"),
    ],
)
def test_the_tuple_editor_leaves_no_grant_on_what_is_being_deleted(
    tenants: tuple[Any, dict[str, str]], catalog_database: PostgresDatabase, table: str, object_id: str, relation: str, target: str
) -> None:
    catalog, _ = tenants
    being_deleted = sql.SQL("UPDATE rask.{} SET deleting_by = 'dex~root', deleting_attempt = 'running', deleting_since = now() WHERE id = %s")
    with psycopg.connect(catalog_database.url, autocommit=True) as connection:
        assert connection.execute(being_deleted.format(sql.Identifier(table)), (object_id,)).rowcount == 1
    before = catalog.store.tuples()

    write = catalog.client.post(TUPLES, json={"user": "dex~zed", "relation": relation, "object": target}, headers=catalog.bearer("root"))

    assert (write.status_code, write.json().get("code")) == (409, 14), write.text
    assert catalog.store.tuples() == before


#: Subjects OpenFGA refuses in every tuple of a rung: one its relation does not name, and one that is no subject at all.
UNNAMEABLE: Final = (
    "role:x",
    "user:*",
    "role:*",
    "project:acme",
    "role:{acme}#member",
    "role:{acme}#asignee",
    "role:{acme}#",
    "role:",
    "role:#assignee",
    "role:a b#assignee",
    "role:a:b#assignee",
    f"role:{'a' * 400}#assignee",
)


@pytest.mark.parametrize(
    ("method", "path", "user", "body"),
    [
        pytest.param("POST", "access/tuples", "root", {"relation": "reader", "object": "warehouse:acme-wh"}, id="tuple-editor"),
        pytest.param("PUT", "projects/acme/members", "alice", {"relation": "member"}, id="members"),
        pytest.param("PUT", "projects/acme/roles/{inner}/assignees", "alice", {}, id="role-assignees"),
        pytest.param("POST", "warehouse/acme-wh/access/grant", "alice", {"relation": "reader"}, id="warehouse-grant"),
        pytest.param("POST", "table/acme-wh$bronze$pages/access/grant", "alice", {"relation": "reader"}, id="table-grant"),
    ],
)
def test_a_subject_no_tuple_can_name_is_a_bad_request_and_not_an_outage(
    tenants: tuple[Any, dict[str, str]], method: str, path: str, user: str, body: dict[str, str]
) -> None:
    catalog, names = tenants
    before = catalog.store.tuples()

    answers = {
        subject: catalog.client.request(
            method, f"/management/v1/{path.format_map(names)}", json={**body, "user": subject.format_map(names)}, headers=catalog.bearer(user)
        )
        for subject in UNNAMEABLE
    }

    assert {subject: (answer.status_code, answer.json().get("code")) for subject, answer in answers.items()} == dict.fromkeys(UNNAMEABLE, (400, 13))
    assert catalog.store.tuples() == before


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param("tuples", {"user": "role:a b#assignee", "relation": "reader", "object": "warehouse:acme-wh"}, id="delete-of-a-subject"),
        pytest.param("tuples", {"user": "dex~zed", "relation": "member", "object": "project:a b"}, id="delete-on-an-object"),
        pytest.param("check", {"user": "role:a b#assignee", "relation": "reader", "object": "warehouse:acme-wh"}, id="check-of-a-subject"),
        pytest.param("check", {"user": "dex~zed", "relation": "member", "object": "project:a b"}, id="check-on-an-object"),
        pytest.param("list-objects", {"user": "role:a b#assignee", "relation": "reader", "type": "warehouse"}, id="list-objects"),
        pytest.param("expand", {"relation": "member", "object": "project:a b"}, id="expand"),
        pytest.param(
            "simulate",
            {
                "user": "dex~zed",
                "relation": "reader",
                "object": "warehouse:acme-wh",
                "hypothetical": [{"user": "role:x", "relation": "reader", "object": "warehouse:acme-wh"}],
            },
            id="simulate",
        ),
    ],
)
def test_the_tuple_editor_answers_a_malformed_question_as_a_bad_request(administered: tuple[Any, Any], path: str, body: dict[str, Any]) -> None:
    catalog, _ = administered

    answer = catalog.client.request("DELETE" if path == "tuples" else "POST", f"/management/v1/access/{path}", json=body, headers=catalog.bearer("root"))

    assert (answer.status_code, answer.json()["code"]) == (400, 13), answer.text
