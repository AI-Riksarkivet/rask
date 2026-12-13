"""The declaring identity makes, marks, changes and releases what git declares, and reads no data (ADR 0235, [[XC-234]]).

One account holds `operator` on the estate root: the operator that reconciles the lakehouse resources a cluster holds
from git. Through the catalog's own doors it makes a project and marks it as git's, takes one that stands only when it
says `adopt`, and hands one back at its release door. While an object is git's, its doors admit that account and refuse
every other caller, the estate's administrator and the project's own admin included.

Against the catalog as deployed, a loopback Dex signing callers in and a real OpenFGA deciding on a store of the test's
own ([[LH-235]]).
"""

from secrets import token_hex
from typing import Any

import psycopg
import pytest
from announcement_filings import filed_doors

from catalog.services import roles, warehouses


PROJECT = "acme"
WAREHOUSE = "acme-wh"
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


def test_the_operator_makes_a_project_git_declares_and_sets_its_protection(estate: Any, administered: Any) -> None:  # noqa: ANN401
    """The estate's administrator, who makes projects at this door, is refused a create of the one git declares, and
    is granted nothing on it. The operator's create, sent again as each reconcile sends it, answers the project as it
    stands, and the project's making is announced once."""
    _, announced = administered
    made = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    declared_again = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    made_again = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(ROOT))

    assert _refusal(made_again) == GIT_OWNS_IT
    assert (made.status_code, made.json()) == (
        200,
        {"project": PROJECT, "warehouses": [], "admins": [], "admins_unanswered": False, "protected": False, "managed_by": "git"},
    )
    assert (declared_again.status_code, declared_again.json()["protected"]) == (200, True), declared_again.text
    assert [event.object_id for event in announced.events if event.action == "project_created"] == [f"project:{PROJECT}"]
    assert (armed.status_code, armed.json()) == (200, {"id": PROJECT, "protected": True})
    assert _project(estate, OPERATOR) == {
        "project": PROJECT,
        "warehouses": [],
        "admins": [],
        "admins_unanswered": False,
        "protected": True,
        "protected_by": estate.person(OPERATOR),
        "managed_by": "git",
    }


def test_a_project_is_marked_only_by_adopting_it_and_released_only_by_its_release(estate: Any, catalog_database: Any) -> None:  # noqa: ANN401
    """A project that stands is not the operator's to change by a create: a plain create is refused, a declared one
    answers that git does not declare it, and each leaves it as it stood and files nothing to announce. Its release
    keeps the admin the operator granted while git held it, and hands that grant to the doors with the project."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    stood = _project(estate, ROOT)

    plain = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(OPERATOR))
    declared = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))
    filed = filed_doors(catalog_database.url, f"project:{PROJECT}")
    after_creates = _project(estate, ROOT)
    adopted = estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    members_door = f"/management/v1/projects/{PROJECT}/members"
    granted = estate.client.put(members_door, json={"user": "dex~bob", "relation": "admin"}, headers=estate.bearer(OPERATOR))
    released = estate.ok(f"/management/v1/projects/{PROJECT}/release", OPERATOR, json={})
    members = estate.client.get(members_door, headers=estate.bearer(ROOT))

    assert (plain.status_code, plain.json()["code"]) == (403, 15)
    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert read.status_code == 404, "the operator reads only what git declares"
    assert filed == []
    as_made = {"project": PROJECT, "warehouses": [], "admins": [f"dex~{ROOT}"], "admins_unanswered": False, "protected": False, "managed_by": "self"}
    assert after_creates == stood == as_made | {"protected_by": None}
    assert adopted == as_made | {"managed_by": "git"}
    assert granted.status_code == 200, granted.text
    assert released == as_made | {"admins": [f"dex~{ROOT}", "dex~bob"]}
    assert members.status_code == 200, members.text
    assert {(m["user"], m["managed_by"]) for m in members.json()["members"]} == {(f"user:dex~{ROOT}", "self"), ("user:dex~bob", "self")}


def test_a_project_git_declares_refuses_every_caller_but_the_operator(estate: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project, and is refused its protection, its delete and its release, and the
    operator's role itself at the raw tuple door, which would let her past each; the operator's delete retires it, and
    takes no force."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})

    herself = {"user": f"user:dex~{ROOT}", "relation": "operator", "object": "estate:rask"}
    promoted = estate.client.post("/management/v1/access/tuples", json=herself, headers=estate.bearer(ROOT))
    protection = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(ROOT))
    delete = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ROOT))
    release = estate.client.post(f"/management/v1/projects/{PROJECT}/release", json={}, headers=estate.bearer(ROOT))
    stands = _project(estate, ROOT)
    forced = estate.client.delete(f"/management/v1/projects/{PROJECT}", params={"force": "true"}, headers=estate.bearer(OPERATOR))
    retired = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))

    assert (promoted.status_code, promoted.json()["code"]) == (403, 15), promoted.text
    assert [_refusal(answer) for answer in (protection, delete, release)] == [GIT_OWNS_IT] * 3
    assert (stands["protected"], stands["managed_by"]) == (False, "git")
    assert (forced.status_code, forced.json()["code"]) == (400, 13)
    assert (retired.status_code, retired.json()["project"]) == (200, PROJECT)


def _warehouse_is_gits(project: str = PROJECT) -> tuple[int, int, str]:
    return GIT_OWNS_IT[0], GIT_OWNS_IT[1], GIT_OWNS_IT[2].replace(f"project:{project}", f"warehouse:{WAREHOUSE}")


def _warehouse(estate: Any) -> dict[str, Any]:  # noqa: ANN401 — the conftest's GovernedCatalog
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(ROOT))
    assert read.status_code == 200, read.text
    return read.json()


@pytest.fixture
def tenant(estate: Any) -> dict[str, str]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A project alice made and administers, and the create body of a warehouse in it on a bucket of the test's own."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    return {"id": WAREHOUSE, "project": PROJECT, "bucket": f"lake-{token_hex(4)}"}


def test_the_operator_makes_a_warehouse_git_declares_and_is_granted_nothing_on_it(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """The operator's create marks the warehouse, links it to its project and names the operator in no tuple; it then
    sets the warehouse's status and protection and reads it, and holds no rung on what the warehouse holds."""
    made = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    held = [t for t in estate.store.tuples() if t[2] == f"warehouse:{WAREHOUSE}"]
    listed = estate.client.get(f"/v1/namespace/{WAREHOUSE}/list", headers=estate.bearer(OPERATOR))
    quarantined = estate.client.post(f"/management/v1/warehouses/{WAREHOUSE}/deactivate", headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/warehouses/{WAREHOUSE}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))

    assert (made.status_code, made.json()["managed_by"]) == (200, "git"), made.text
    assert (f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}") in held
    assert [t for t in held if t[0] == estate.person(OPERATOR)] == []
    assert (quarantined.status_code, armed.status_code) == (200, 200)
    seen = read.json()
    assert (read.status_code, seen["status"], seen["protected"], seen["managed_by"]) == (200, "deactivated", True, "git")
    assert (listed.status_code, listed.json()["code"]) == (403, 15)


def test_a_warehouse_is_marked_only_by_adopting_it_and_released_only_by_its_release(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """A warehouse made at its doors is not the operator's to change by a create or to read: a declared create answers
    that git does not declare it and leaves it as it stood. Its release hands the rungs the operator granted on it to
    the doors, so the estate's admin offboards their grantee."""
    stood = estate.ok("/management/v1/warehouses", ROOT, json=tenant)

    declared = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))
    after_create = _warehouse(estate)
    adopted = estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git", "adopt": True})
    plain = estate.client.post("/management/v1/warehouses", json=tenant, headers=estate.bearer(ROOT))
    estate.ok(f"/management/v1/warehouse/{WAREHOUSE}/access/grant", OPERATOR, json={"user": "dex~carol", "relation": "reader"})
    released = estate.ok(f"/management/v1/warehouses/{WAREHOUSE}/release", OPERATOR, json={})
    offboarded = estate.client.delete("/management/v1/access/principals/dex~carol", headers=estate.bearer(ROOT))

    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert (read.status_code, read.json()["code"]) == (403, 15), "the operator reads only what git declares"
    assert after_create == stood
    assert adopted == stood | {"managed_by": "git"}
    assert _refusal(plain) == _warehouse_is_gits()
    assert released == stood
    assert offboarded.status_code == 200, offboarded.text


def test_a_warehouse_git_declares_refuses_every_caller_but_the_operator(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """alice administers the warehouse's project and is refused its status, its protection, its delete and its
    release; the operator's delete ends it, takes no cascade, purge or force, and leaves the kept bucket to its project."""
    estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git"})
    door = f"/management/v1/warehouses/{WAREHOUSE}"

    refused = [
        estate.client.post(f"{door}/deactivate", headers=estate.bearer(ROOT)),
        estate.client.post(f"{door}/protection", json={"protected": True}, headers=estate.bearer(ROOT)),
        estate.client.delete(door, headers=estate.bearer(ROOT)),
        estate.client.post(f"{door}/release", json={}, headers=estate.bearer(ROOT)),
    ]
    stands = _warehouse(estate)
    destroying = [estate.client.delete(door, params={flag: "true"}, headers=estate.bearer(OPERATOR)) for flag in ("cascade", "purge_bucket", "force")]
    ended = estate.client.delete(door, headers=estate.bearer(OPERATOR))
    brought_back = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    purged = estate.client.delete(door, params={"purge_bucket": "true"}, headers=estate.bearer(ROOT))

    assert [_refusal(answer) for answer in refused] == [_warehouse_is_gits()] * 4
    assert (stands["status"], stands.get("protected"), stands["managed_by"]) == ("active", None, "git")
    assert [(answer.status_code, answer.json()["code"]) for answer in destroying] == [(400, 13)] * 3
    assert (ended.status_code, ended.json()["id"]) == (200, WAREHOUSE)
    assert (brought_back.status_code, brought_back.json()["type"]) == (409, NOT_GITS), "a kept bucket comes back as git's only by adopting it"
    assert (purged.status_code, purged.json().get("bucket_purged")) == (200, True), "the kept bucket is its project's to purge"


def test_a_create_that_read_a_warehouse_before_git_declared_it_changes_nothing(
    estate: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    tenant: dict[str, str],
    catalog_database: Any,  # noqa: ANN401 — the root conftest's PostgresDatabase
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """alice's create reads her warehouse while its doors manage it; git's mark lands before her write, which is then
    judged against the row it locks."""
    estate.ok("/management/v1/warehouses", ROOT, json=tenant)
    provision = warehouses.provision_bucket

    def provisioned_then_declared(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 — the provision's own arguments
        provision(*args, **kwargs)
        with psycopg.connect(catalog_database.url, autocommit=True) as rival:
            rival.execute("UPDATE rask.warehouses SET managed_by = 'git' WHERE id = %s", (WAREHOUSE,))

    monkeypatch.setattr(warehouses, "provision_bucket", provisioned_then_declared)

    late = estate.client.post("/management/v1/warehouses", json=tenant | {"protected": True}, headers=estate.bearer(ROOT))

    assert _refusal(late) == _warehouse_is_gits()
    stands = _warehouse(estate)
    assert (stands.get("protected"), stands["managed_by"]) == (None, "git")


def test_the_operators_delete_refuses_a_warehouse_whose_trash_holds_a_dropped_table(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """A dropped table can still be undropped by its owner; the operator, who holds no rung on it, does not end that."""
    recoverable = {"delete_profile": {"mode": "soft", "grace_days": 7}}
    estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git"} | recoverable)
    namespace, table = f"{WAREHOUSE}$raw", f"{WAREHOUSE}$raw$pages"
    estate.ok(f"/v1/namespace/{namespace}/create", ROOT, json={})
    estate.create_table(ROOT, table)
    estate.ok(f"/v1/table/{table}/drop", ROOT, json={})
    estate.ok(f"/v1/namespace/{namespace}/drop", ROOT, json={})

    refused = estate.client.delete(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))

    assert (refused.status_code, refused.json().get("holds")) == (409, [table])
    assert _warehouse(estate)["managed_by"] == "git"


def test_a_declared_warehouse_whose_delete_stopped_is_released_to_its_project(estate: Any, tenant: dict[str, str], catalog_database: Any) -> None:  # noqa: ANN401
    """The operator's delete started and stopped; its release still hands the warehouse to alice, whose delete ends it."""
    estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git"})
    with psycopg.connect(catalog_database.url, autocommit=True) as stopped:
        stopped.execute(
            "UPDATE rask.warehouses SET deleting_by = 'operator', deleting_attempt = 'stopped', deleting_since = now() - interval '1 day' WHERE id = %s",
            (WAREHOUSE,),
        )

    released = estate.client.post(f"/management/v1/warehouses/{WAREHOUSE}/release", json={}, headers=estate.bearer(OPERATOR))
    ended = estate.client.delete(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(ROOT))

    assert (released.status_code, released.json().get("managed_by")) == (200, "self"), released.text
    assert ended.status_code == 200, ended.text


ROLES = f"/management/v1/projects/{PROJECT}/roles"


def _role_is_gits(role_id: str) -> tuple[int, int, str]:
    return (
        403,
        15,
        f"role:{role_id} is declared in git, which owns who is in it and its existence. Change its declaration in git; a door admits only the identity that reconciles it.",
    )


@pytest.fixture
def declared_project(estate: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The estate, holding a project alice made and administers and the operator then took over for git."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    return estate


def _role_tuples(estate: Any, role_id: str) -> list[tuple[str, str, str]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    return sorted(t for t in estate.store.tuples() if f"role:{role_id}" in (t[0].split("#")[0], t[2]))


def test_the_operator_makes_a_role_git_declares_and_fills_it_and_is_granted_nothing(declared_project: Any) -> None:  # noqa: ANN401
    """The estate's administrator, who makes roles in the project, is refused a declared create; the operator's plain
    create is the missing project's, and its declared one, sent again, answers the role as it stands with the
    description it names."""
    estate = declared_project
    declared = {"name": "analysts", "managed_by": "git"}

    by_root = estate.client.post(ROLES, json=declared, headers=estate.bearer(ROOT))
    plain = estate.client.post(ROLES, json={"name": "analysts"}, headers=estate.bearer(OPERATOR))
    made = estate.client.post(ROLES, json=declared, headers=estate.bearer(OPERATOR))
    role = made.json()
    filled = estate.client.put(f"{ROLES}/{role['id']}/assignees", json={"user": "dex~dave"}, headers=estate.bearer(OPERATOR))
    again = estate.client.post(ROLES, json=declared | {"description": "reads the lake"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"{ROLES}/{role['id']}", headers=estate.bearer(OPERATOR))

    assert _refusal(by_root) == (403, 15, "can_declare_roles on estate:rask is required to declare a role as git's")
    assert (plain.status_code, plain.json()["code"]) == (404, 1)
    assert (made.status_code, role["name"], role["managed_by"], role["assignees"]) == (201, "analysts", "git", [])
    assert (filled.status_code, filled.json()["assignees"]) == (200, [estate.person("dave")])
    as_filled = role | {"description": "reads the lake", "assignees": [estate.person("dave")]}
    assert (again.status_code, again.json()) == (200, as_filled)
    assert (read.status_code, read.json()) == (200, as_filled)
    assert _role_tuples(estate, role["id"]) == [
        (f"project:{PROJECT}", "project", f"role:{role['id']}"),
        (estate.person("dave"), "assignee", f"role:{role['id']}"),
    ]


def test_a_role_is_marked_only_by_adopting_it_and_released_only_by_its_release(declared_project: Any) -> None:  # noqa: ANN401
    """A role that stands is not the operator's to change: its declared create answers that git does not declare it,
    and it may neither read, fill nor end it, before it adopts it and after it releases it. Adopted, the role keeps
    whoever is in it and takes the description its declaration names, here none."""
    estate = declared_project
    stood = estate.client.post(ROLES, json={"name": "analysts", "description": "reads the lake"}, headers=estate.bearer(ROOT)).json()
    role, assignees = f"{ROLES}/{stood['id']}", f"{ROLES}/{stood['id']}/assignees"
    estate.client.put(assignees, json={"user": "dex~dave"}, headers=estate.bearer(ROOT))
    as_made = stood | {"assignees": [estate.person("dave")]}

    def refused_to_the_operator() -> list[int]:
        operator = estate.bearer(OPERATOR)
        return [
            estate.client.get(role, headers=operator).status_code,
            estate.client.put(assignees, json={"user": "dex~erin"}, headers=operator).status_code,
            estate.client.delete(role, headers=operator).status_code,
            estate.client.post(f"{role}/release", headers=operator).status_code,
        ]

    declared = estate.client.post(ROLES, json={"name": "analysts", "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    before = refused_to_the_operator()
    after_creates = estate.client.get(role, headers=estate.bearer(ROOT)).json()
    adopted = estate.client.post(ROLES, json={"name": "analysts", "managed_by": "git", "adopt": True}, headers=estate.bearer(OPERATOR))
    released = estate.client.post(f"{role}/release", headers=estate.bearer(OPERATOR))
    after = refused_to_the_operator()
    refilled = estate.client.put(assignees, json={"user": "dex~erin"}, headers=estate.bearer(ROOT))

    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert before == after == [404] * 4
    assert after_creates == as_made
    as_declared = as_made | {"description": None}
    assert (adopted.status_code, adopted.json()) == (200, as_declared | {"managed_by": "git"})
    assert (released.status_code, released.json()) == (200, as_declared)
    assert (refilled.status_code, refilled.json()["assignees"]) == (200, sorted([estate.person("dave"), estate.person("erin")]))


def test_a_role_git_declares_refuses_every_caller_but_the_operator(declared_project: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project, and is refused filling, emptying, ending and releasing the role;
    she still reads it and grants to it, and the operator's delete ends it with every tuple of it."""
    estate = declared_project
    made = estate.client.post(ROLES, json={"name": "analysts", "managed_by": "git"}, headers=estate.bearer(OPERATOR)).json()
    role, assignees = f"{ROLES}/{made['id']}", f"{ROLES}/{made['id']}/assignees"
    estate.client.put(assignees, json={"user": "dex~dave"}, headers=estate.bearer(OPERATOR))
    root = estate.bearer(ROOT)

    refused = [
        estate.client.put(assignees, json={"user": "dex~erin"}, headers=root),
        estate.client.request("DELETE", assignees, json={"user": "dex~dave"}, headers=root),
        estate.client.delete(role, headers=root),
        estate.client.post(f"{role}/release", headers=root),
    ]
    stands = estate.client.get(role, headers=root)
    ended = estate.client.delete(role, headers=estate.bearer(OPERATOR))

    assert [_refusal(answer) for answer in refused] == [_role_is_gits(made["id"])] * 4
    assert (stands.status_code, stands.json()["assignees"], stands.json()["managed_by"]) == (200, [estate.person("dave")], "git")
    assert (ended.status_code, ended.json()["tuples_revoked"]) == (200, 2)
    assert _role_tuples(estate, made["id"]) == []


def test_the_operator_fills_a_role_that_administers_a_project_and_may_not_empty_it(declared_project: Any) -> None:  # noqa: ANN401
    """The role is the project's only administrator. The operator, which holds no rung on the project, puts a person in
    it on the verb it declares administrators by; the last person in it is nobody's to remove, the operator's
    included, and the operator may not put itself in it."""
    estate = declared_project
    made = estate.client.post(ROLES, json={"name": "admins", "managed_by": "git"}, headers=estate.bearer(OPERATOR)).json()
    assignees, members = f"{ROLES}/{made['id']}/assignees", f"/management/v1/projects/{PROJECT}/members"
    operator = estate.bearer(OPERATOR)
    first = estate.client.put(assignees, json={"user": "dex~dave"}, headers=operator)
    handed = [
        estate.client.put(members, json={"user": f"role:{made['id']}#assignee", "relation": "admin"}, headers=estate.bearer(ROOT)),
        estate.client.request("DELETE", members, json={"user": f"dex~{ROOT}", "relation": "admin"}, headers=estate.bearer("dave")),
    ]

    itself = estate.client.put(assignees, json={"user": f"dex~{OPERATOR}"}, headers=operator)
    second = estate.client.put(assignees, json={"user": "dex~erin"}, headers=operator)
    emptied = [estate.client.request("DELETE", assignees, json={"user": f"dex~{person}"}, headers=operator) for person in ("erin", "dave")]

    assert [answer.status_code for answer in (first, *handed)] == [200] * 3
    assert (itself.status_code, itself.json()["code"]) == (403, 15)
    assert (second.status_code, second.json()["assignees"]) == (200, sorted([estate.person("dave"), estate.person("erin")]))
    assert [(answer.status_code, answer.json().get("code")) for answer in emptied] == [(200, None), (409, 14)]


def test_nobody_but_the_operator_decides_who_a_declared_role_reaches_or_whether_it_stands(estate: Any) -> None:  # noqa: ANN401
    """A declared role belongs to a project git declares and holds only roles git declares, so neither the admin of an
    undeclared project, who may delete it, nor whoever fills an undeclared role decides anything of it: each way to
    that is refused, and names what stands in its way."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    operator, root = estate.bearer(OPERATOR), estate.bearer(ROOT)
    declared = {"name": "analysts", "managed_by": "git"}
    in_an_undeclared_project = estate.client.post(ROLES, json=declared, headers=operator)
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    analysts = estate.client.post(ROLES, json=declared, headers=operator).json()["id"]
    helpers = estate.client.post(ROLES, json={"name": "helpers"}, headers=root).json()["id"]
    staff = estate.client.post(ROLES, json={"name": "staff"}, headers=root).json()["id"]
    estate.client.put(f"{ROLES}/{staff}/assignees", json={"user": f"role:{helpers}#assignee"}, headers=root)

    an_undeclared_role_in_it = estate.client.put(f"{ROLES}/{analysts}/assignees", json={"user": f"role:{helpers}#assignee"}, headers=operator)
    adopting_its_holder = estate.client.post(ROLES, json={"name": "staff", "managed_by": "git", "adopt": True}, headers=operator)
    estate.ok(ROLES, OPERATOR, json={"name": "helpers", "managed_by": "git", "adopt": True})
    nested = estate.client.put(f"{ROLES}/{analysts}/assignees", json={"user": f"role:{helpers}#assignee"}, headers=operator)
    releasing_the_nested = estate.client.post(f"{ROLES}/{helpers}/release", headers=operator)
    releasing_the_project = estate.client.post(f"/management/v1/projects/{PROJECT}/release", json={}, headers=operator)

    assert _refusal(in_an_undeclared_project)[:2] == (409, 2)
    assert in_an_undeclared_project.json()["type"] == NOT_GITS
    assert _refusal(an_undeclared_role_in_it) == (
        400,
        13,
        "role 'analysts' is declared in git and holds only roles git declares: 'helpers' is filled at its own doors",
    )
    assert (adopting_its_holder.status_code, adopting_its_holder.json()["code"], adopting_its_holder.json()["type"]) == (409, 2, NOT_GITS)
    assert estate.client.get(f"{ROLES}/{staff}", headers=root).json()["managed_by"] == "self"
    assert (nested.status_code, nested.json()["assignees"]) == (200, [f"role:{helpers}#assignee"])
    assert (releasing_the_nested.status_code, releasing_the_nested.json()["holds"]) == (409, [f"role:{analysts}"])
    assert (releasing_the_project.status_code, releasing_the_project.json()["holds"]) == (409, [f"role:{analysts}", f"role:{helpers}"])
    assert _project(estate, ROOT)["managed_by"] == "git"


def test_a_declared_role_made_while_its_project_is_released_is_not_made(
    declared_project: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: Any,  # noqa: ANN401 — the root conftest's PostgresDatabase
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The create reads its project while git declares it; the project's release lands before the role's row, which is
    then judged against the project's row as it locks it, and leaves no role and no tuple of one."""
    estate = declared_project
    read_named = roles.read_named

    async def released_then_read(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the read's own arguments and answer
        with psycopg.connect(catalog_database.url, autocommit=True) as rival:
            rival.execute("UPDATE rask.projects SET managed_by = NULL WHERE id = %s", (PROJECT,))
        return await read_named(*args, **kwargs)

    monkeypatch.setattr(roles, "read_named", released_then_read)

    late = estate.client.post(ROLES, json={"name": "analysts", "managed_by": "git"}, headers=estate.bearer(OPERATOR))

    assert (late.status_code, late.json()["code"], late.json()["type"]) == (409, 2, NOT_GITS)
    assert estate.client.get(ROLES, headers=estate.bearer(ROOT)).json() == {"roles": []}
    assert [t for t in estate.store.tuples() if t[2].startswith("role:")] == []


def test_an_adopt_marks_only_the_role_it_judged(
    declared_project: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog_database: Any,  # noqa: ANN401 — the root conftest's PostgresDatabase
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The adopt reads a role git declares, so it reads nothing of what the role holds; the role's release lands before
    the claim, which then finds another mark than the one judged and marks nothing."""
    estate = declared_project
    operator = estate.bearer(OPERATOR)
    declared = {"name": "analysts", "managed_by": "git", "adopt": True}
    role = estate.client.post(ROLES, json=declared, headers=operator).json()["id"]
    claim_role = roles.claim_role

    async def released_then_claimed(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 — the claim's own arguments and answer
        with psycopg.connect(catalog_database.url, autocommit=True) as rival:
            rival.execute("UPDATE rask.roles SET managed_by = NULL WHERE id = %s", (role,))
        return await claim_role(*args, **kwargs)

    monkeypatch.setattr(roles, "claim_role", released_then_claimed)

    late = estate.client.post(ROLES, json=declared, headers=operator)

    assert _refusal(late) == (409, 14, f"role:{role} changed while it was claimed; retry")
    assert estate.client.get(f"{ROLES}/{role}", headers=estate.bearer(ROOT)).json()["managed_by"] == "self"


NAMESPACE, TABLE = f"{WAREHOUSE}$sales", f"{WAREHOUSE}$sales$orders"
#: The four doors the operator hands a rung out at: a project's members and access doors, a warehouse's and a namespace's.
MEMBERS = f"/management/v1/projects/{PROJECT}/members"
ON_PROJECT, ON_WAREHOUSE, ON_NAMESPACE = (
    f"/management/v1/projects/{PROJECT}/access",
    f"/management/v1/warehouse/{WAREHOUSE}/access",
    f"/management/v1/namespace/{NAMESPACE}/access",
)


@pytest.fixture
def lake(estate: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """acme, which alice made and administers, its warehouse, which bob owns, and in it a namespace holding one table of
    two rows; the operator holds nothing on any of them."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    estate.store.write((f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"), (estate.person("bob"), "owner", f"warehouse:{WAREHOUSE}"))
    estate.ok(f"/v1/namespace/{NAMESPACE}/create", "bob", json={})
    estate.create_table("bob", TABLE)
    return estate


def _held_by(estate: Any, person: str) -> set[tuple[str, str]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Each ``(relation, object)`` a tuple of the store names ``person`` in, a namespace by its name."""
    namespace = f"namespace:{estate.uuid('namespace', NAMESPACE, 'bob')}"
    return {(relation, NAMESPACE if obj == namespace else obj) for user, relation, obj in estate.store.tuples() if user == estate.person(person)}


def test_the_operator_grants_and_revokes_a_rung_on_a_project_a_warehouse_and_a_namespace(lake: Any) -> None:  # noqa: ANN401
    """Holding no rung on any of them, the operator hands carol a rung at each grant door, reads the project's members
    where it hands them out, its own grant marked as git's and the creator's as the door's, and takes each back. It may not name itself, neither a table's rungs nor the estate's own
    warehouse's are its to hand out, and a namespace nobody made is answered as absent."""
    operator, carol = lake.bearer(OPERATOR), {"user": "dex~carol"}
    rungs = [(ON_PROJECT, "decider"), (ON_WAREHOUSE, "reader"), (ON_NAMESPACE, "writer")]

    granted = [lake.client.post(f"{door}/grant", json=carol | {"relation": rung}, headers=operator) for door, rung in rungs]
    again = lake.client.post(f"{ON_WAREHOUSE}/grant", json=carol | {"relation": "reader"}, headers=operator)
    granted.append(lake.client.put(MEMBERS, json=carol | {"relation": "member"}, headers=operator))
    held = _held_by(lake, "carol")
    members = lake.client.get(MEMBERS, headers=operator)
    itself = [
        lake.client.post(f"{ON_WAREHOUSE}/grant", json={"user": f"dex~{OPERATOR}", "relation": "owner"}, headers=operator),
        lake.client.put(MEMBERS, json={"user": f"dex~{OPERATOR}", "relation": "admin"}, headers=operator),
    ]
    on_a_table = lake.client.post(f"/management/v1/table/{TABLE}/access/grant", json=carol | {"relation": "reader"}, headers=operator)
    the_estates = lake.client.post("/management/v1/warehouse/lance_catalog/access/grant", json=carol | {"relation": "reader"}, headers=operator)
    absent = lake.client.post(f"/management/v1/namespace/{WAREHOUSE}$nowhere/access/grant", json=carol | {"relation": "reader"}, headers=operator)
    revoked = [lake.client.post(f"{door}/revoke", json=carol | {"relation": rung}, headers=operator) for door, rung in rungs]
    revoked.append(lake.client.request("DELETE", MEMBERS, json=carol | {"relation": "member"}, headers=operator))

    assert [answer.status_code for answer in (*granted, *revoked)] == [200] * 8, [answer.text for answer in (*granted, *revoked)]
    assert [answer.json()["changed"] for answer in (*granted[:3], again, *revoked[:3])] == [True] * 3 + [False] + [True] * 3
    assert held == {("decider", f"project:{PROJECT}"), ("member", f"project:{PROJECT}"), ("reader", f"warehouse:{WAREHOUSE}"), ("writer", NAMESPACE)}
    assert members.status_code == 200, members.text
    assert {(m["user"], m["relation"], m["managed_by"]) for m in members.json()["members"]} == {
        (f"user:dex~{ROOT}", "admin", "self"),
        ("user:dex~carol", "member", "git"),
    }
    refused = [(answer.status_code, answer.json()["code"]) for answer in (*itself, on_a_table, the_estates, absent)]
    assert refused == [(403, 15)] * 4 + [(404, 1)]
    assert (_held_by(lake, "carol"), _held_by(lake, OPERATOR)) == (set(), {("operator", "estate:rask")})


def test_the_operator_reads_the_rungs_it_granted_and_which_still_stand(lake: Any) -> None:  # noqa: ANN401
    """The operator reads back, on a project, a warehouse and a namespace, each rung it granted there and whether the
    store still holds it: one alice deleted at the raw tuple door is listed as not held. A rung it asks for that the store
    already held, granted at a door, is listed too, since git declares it: erin's reader, which bob granted, and dave's
    membership, which the estate's administrator granted ([[LH-633]]), each as not written by the operator. Its revoke of
    either leaves the rung standing and drops it from the list. A rung granted at a door that the operator never asked
    for is not listed (frank's). A plain member of the project is refused the read."""
    operator, carol = lake.bearer(OPERATOR), {"user": "dex~carol"}
    rungs = [(ON_PROJECT, "decider"), (ON_WAREHOUSE, "reader"), (ON_NAMESPACE, "writer")]
    lake.client.put(MEMBERS, json={"user": "dex~dave", "relation": "member"}, headers=lake.bearer(ROOT)).raise_for_status()
    for person in ("erin", "frank"):
        lake.ok(f"{ON_WAREHOUSE}/grant", "bob", json={"user": f"dex~{person}", "relation": "reader"})
    for door, rung in rungs:
        lake.ok(f"{door}/grant", OPERATOR, json=carol | {"relation": rung})
    held_already = lake.client.post(f"{ON_WAREHOUSE}/grant", json={"user": "dex~erin", "relation": "reader"}, headers=operator)
    member_already = lake.client.put(MEMBERS, json={"user": "dex~dave", "relation": "member"}, headers=operator)
    assert (held_already.status_code, held_already.json().get("changed"), member_already.status_code) == (200, False, 200), held_already.text
    namespace = f"namespace:{lake.uuid('namespace', NAMESPACE, 'bob')}"
    taken = {"user": "user:dex~carol", "relation": "writer", "object": namespace}
    lake.client.request("DELETE", "/management/v1/access/tuples", json=taken, headers=lake.bearer(ROOT)).raise_for_status()

    declared = [lake.client.get(f"{door}/declared", headers=operator) for door, _ in rungs]
    refused = lake.client.get(f"{ON_PROJECT}/declared", headers=lake.bearer("dave"))
    let_go = lake.client.post(f"{ON_WAREHOUSE}/revoke", json={"user": "dex~erin", "relation": "reader"}, headers=operator)
    lake.client.request("DELETE", MEMBERS, json={"user": "dex~dave", "relation": "member"}, headers=operator).raise_for_status()
    after = [lake.client.get(f"{door}/declared", headers=operator).json() for door in (ON_PROJECT, ON_WAREHOUSE)]

    def git(grantee: str, relation: str, *, held: bool = True, written: bool = True) -> dict[str, Any]:
        return {"grantee": grantee, "relation": relation, "held": held, "written": written}

    assert [answer.status_code for answer in declared] == [200] * 3, [answer.text for answer in declared]
    assert [answer.json() for answer in declared] == [
        {"grants": [git("dex~carol", "decider"), git("dex~dave", "member", written=False)]},
        {"grants": [git("dex~carol", "reader"), git("dex~erin", "reader", written=False)]},
        {"grants": [git("dex~carol", "writer", held=False)]},
    ]
    assert (refused.status_code, refused.json()["code"]) == (403, 15), refused.text
    assert (let_go.status_code, let_go.json()["changed"]) == (200, False), let_go.text
    assert ("reader", f"warehouse:{WAREHOUSE}") in _held_by(lake, "erin")
    assert ("member", f"project:{PROJECT}") in _held_by(lake, "dave")
    assert after == [{"grants": [git("dex~carol", "decider")]}, {"grants": [git("dex~carol", "reader")]}]

    # gina's reader, found at bob's door and recorded as not written, is deleted at the raw tuple door, which leaves the
    # record; the operator's next ask writes the tuple, so the record says written and its revoke takes the tuple.
    gina = {"user": "dex~gina", "relation": "reader"}
    lake.ok(f"{ON_WAREHOUSE}/grant", "bob", json=gina)
    lake.ok(f"{ON_WAREHOUSE}/grant", OPERATOR, json=gina)
    raw = {"user": "user:dex~gina", "relation": "reader", "object": f"warehouse:{WAREHOUSE}"}
    lake.client.request("DELETE", "/management/v1/access/tuples", json=raw, headers=lake.bearer(ROOT)).raise_for_status()
    written = lake.client.post(f"{ON_WAREHOUSE}/grant", json=gina, headers=operator)
    listed = lake.client.get(f"{ON_WAREHOUSE}/declared", headers=operator).json()
    taken_back = lake.client.post(f"{ON_WAREHOUSE}/revoke", json=gina, headers=operator)
    assert (written.json()["changed"], listed) == (True, {"grants": [git("dex~carol", "reader"), git("dex~gina", "reader")]}), written.text
    assert (taken_back.json()["changed"], _held_by(lake, "gina")) == (True, set()), taken_back.text


@pytest.mark.parametrize(
    ("method", "door", "body"),
    [
        pytest.param("POST", f"/v1/table/{TABLE}/describe", {}, id="a-tables-description"),
        pytest.param("POST", f"/v1/table/{TABLE}/count_rows", {}, id="a-read-of-its-rows"),
        pytest.param("POST", f"/v1/table/{TABLE}/delete", {"predicate": "true"}, id="a-write"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/maintenance/preview", {}, id="its-maintenance"),
        pytest.param("POST", f"/management/v1/table/{TABLE}/credentials", {"tier": "read"}, id="a-vended-credential"),
        pytest.param("POST", f"/v1/namespace/{NAMESPACE}/describe", {}, id="a-namespaces-description"),
        pytest.param("POST", f"/v1/table/{WAREHOUSE}$sales$made/declare", {}, id="a-create-in-the-namespace"),
        pytest.param("GET", "/management/v1/access/tuples", None, id="the-raw-tuples-read"),
        pytest.param(
            "POST",
            "/management/v1/access/tuples",
            {"user": f"user:dex~{OPERATOR}", "relation": "owner", "object": f"warehouse:{WAREHOUSE}"},
            id="a-raw-tuple-write",
        ),
        pytest.param(
            "DELETE", "/management/v1/access/tuples", {"user": "user:dex~bob", "relation": "owner", "object": f"warehouse:{WAREHOUSE}"}, id="a-raw-tuple-delete"
        ),
    ],
)
def test_the_operator_is_refused_every_data_rung_every_vend_and_the_raw_tuple_door(lake: Any, method: str, door: str, body: dict[str, Any] | None) -> None:  # noqa: ANN401
    """What the operator declares gives it no way into what a tenant holds: each data door, the vend and the raw tuple
    door answer it as they answer a caller who holds nothing, and the store is as it was."""
    before = sorted(lake.store.tuples())

    answer = lake.client.request(method, door, json=body, headers=lake.bearer(OPERATOR))

    assert (answer.status_code, answer.json()["code"]) == (403, 15), answer.text
    assert sorted(lake.store.tuples()) == before


def test_the_operator_may_not_take_a_projects_last_administrator(lake: Any) -> None:  # noqa: ANN401
    """dave administers acme because git declares it, and alone once alice leaves: the operator's revoke of him is
    refused as anyone's is, and he administers it still."""
    operator, dave = lake.bearer(OPERATOR), {"user": "dex~dave", "relation": "admin"}
    assert lake.client.put(MEMBERS, json=dave, headers=operator).status_code == 200
    assert lake.client.request("DELETE", MEMBERS, json={"user": f"dex~{ROOT}", "relation": "admin"}, headers=lake.bearer("dave")).status_code == 200

    refused = lake.client.request("DELETE", MEMBERS, json=dave, headers=operator)

    assert (refused.status_code, refused.json()["code"]) == (409, 14), refused.text
    assert ("admin", f"project:{PROJECT}") in _held_by(lake, "dave")
