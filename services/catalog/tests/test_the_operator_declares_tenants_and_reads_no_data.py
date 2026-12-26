"""The operator makes, changes and releases the projects, warehouses, roles and grants git declares, and reads no data.

It is the one account holding `operator` on the estate. It takes over an object that already stands only with `adopt`,
and gives it back at the release door. While git declares an object, its doors refuse everybody else, admins included.
"""

import logging
from secrets import token_hex
from typing import Any

import psycopg
import pytest
from announcement_filings import filed_doors
from lance_namespace import ServiceUnavailableError

from catalog.services import roles, warehouses
from lakehouse.database import Database
from lakehouse.governed import fga_reads
from lakehouse.governed.audit import AUDIT_LOGGER
from lakehouse.records.maintenance_policies import governing_policy


PROJECT = "acme"
WAREHOUSE = "acme-wh"
NAMESPACE, TABLE = f"{WAREHOUSE}$sales", f"{WAREHOUSE}$sales$orders"
#: The doors of the project's maintenance policy, and of managed access on the warehouse.
POLICY, MANAGED_ACCESS = f"/management/v1/project/{PROJECT}/policy", f"/management/v1/warehouse/{WAREHOUSE}/managed-access"
#: The estate's administrator, and the account holding `operator` on the estate and nothing else.
ROOT, OPERATOR = "alice", "reconciler"
#: How every door refuses a change to what git declares.
GIT_OWNS_IT = (
    403,
    15,
    f"project:{PROJECT} is declared in git, which owns its deletion protection, maintenance policy and existence. "
    "Change its declaration in git; a door admits only the identity that reconciles it.",
)
#: The problem type of a declared create that found an object git does not declare. `adopt` is the way past it.
NOT_GITS = "https://lance.org/problems/notdeclaredbygiterror"


@pytest.fixture
def estate(administered: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter double
    """An estate alice administers, with the operator on its root and a double that keeps what its doors announce."""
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
    """Each reconcile sends the create again. It answers the project as it stands, and the making is announced once.

    The estate's administrator is refused a create of a project git declares and is granted nothing on it. The operator
    reads the project whole, also when it holds a grant that alone would show it only a part.
    """
    _, announced = administered
    made = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    declared_again = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    made_again = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(ROOT))

    assert _refusal(made_again) == GIT_OWNS_IT
    assert (made.status_code, made.json()) == (
        200,
        {"project": PROJECT, "warehouses": [], "admins": [], "admins_unanswered": False, "protected": False, "protected_by": None, "managed_by": "git"},
    )
    assert (declared_again.status_code, declared_again.json()["protected"]) == (200, True), declared_again.text
    assert [event.object_id for event in announced.events if event.action == "project_created"] == [f"project:{PROJECT}"]
    assert (armed.status_code, armed.json()) == (200, {"id": PROJECT, "protected": True})
    estate.store.write((estate.person(OPERATOR), "describer", f"project:{PROJECT}"))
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
    """Neither a plain nor a declared create changes a project that stands, and neither announces anything.

    The release keeps the admin the operator granted, and that grant is then the doors' to revoke.
    """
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
    unprotected = {"protected": False, "protected_by": None}
    as_made = {"project": PROJECT, "warehouses": [], "admins": [f"dex~{ROOT}"], "admins_unanswered": False, "managed_by": "self"} | unprotected
    assert after_creates == stood == as_made
    assert adopted == as_made | {"managed_by": "git"}
    assert granted.status_code == 200, granted.text
    assert released == as_made | {"admins": [f"dex~{ROOT}", "dex~bob"]}
    assert members.status_code == 200, members.text
    assert {(m["user"], m["managed_by"]) for m in members.json()["members"]} == {(f"user:dex~{ROOT}", "self"), ("user:dex~bob", "self")}


def test_a_project_git_declares_refuses_every_caller_but_the_operator(estate: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project. She may not grant herself `operator` at the raw tuple door either,
    which would let her past every other refusal.
    """
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})

    herself = {"user": f"user:dex~{ROOT}", "relation": "operator", "object": "estate:rask"}
    promoted = estate.client.post("/management/v1/access/tuples", json=herself, headers=estate.bearer(ROOT))
    protection = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(ROOT))
    delete = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ROOT))
    release = estate.client.post(f"/management/v1/projects/{PROJECT}/release", json={}, headers=estate.bearer(ROOT))
    estate.ok(f"{POLICY}/set", OPERATOR, json={"retention_days": 30})
    policy = [
        estate.client.post(f"{POLICY}/set", json={"retention_days": 1}, headers=estate.bearer(ROOT)),
        estate.client.post(f"{POLICY}/delete", headers=estate.bearer(ROOT)),
    ]
    kept = estate.ok(f"{POLICY}/describe", ROOT)
    stands = _project(estate, ROOT)
    forced = estate.client.delete(f"/management/v1/projects/{PROJECT}", params={"force": "true"}, headers=estate.bearer(OPERATOR))
    retired = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))

    assert (promoted.status_code, promoted.json()["code"]) == (403, 15), promoted.text
    assert [_refusal(answer) for answer in (protection, delete, release, *policy)] == [GIT_OWNS_IT] * 5
    assert kept["retention_days"] == 30, "a refused change of the policy landed"
    assert (stands["protected"], stands["managed_by"]) == (False, "git")
    assert (forced.status_code, forced.json()["code"]) == (400, 13)
    assert (retired.status_code, retired.json()["project"]) == (200, PROJECT)


def test_a_policy_the_operator_sets_before_a_project_has_a_warehouse_governs_the_tables_made_in_it_later(
    estate: Any,  # noqa: ANN401
    maintenance_database: Database,
) -> None:
    """Maintenance reads that policy as the table's. The operator reads it back and removes it, and does neither once the
    project is released."""
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git"})
    declared = {"retention_days": 30, "retain_versions": None, "cleanup_enabled": False}

    estate.ok(f"{POLICY}/set", OPERATOR, json=declared)
    read = estate.ok(f"{POLICY}/describe", OPERATOR)
    estate.ok("/management/v1/warehouses", OPERATOR, json={"id": WAREHOUSE, "project": PROJECT, "bucket": f"lake-{token_hex(4)}", "managed_by": "git"})
    estate.store.write((estate.person("bob"), "owner", f"warehouse:{WAREHOUSE}"))
    estate.ok(f"/v1/namespace/{NAMESPACE}/create", "bob", json={})
    estate.create_table("bob", TABLE)
    governs = estate.ok(f"/management/v1/table/{TABLE}/policy/describe", "bob")["effective"]
    location, uuid = estate.ok(f"/v1/table/{TABLE}/describe", "bob", json={})["location"], estate.uuid("table", TABLE, "bob")
    in_a_pass = maintenance_database.read_blocking(lambda session: governing_policy(session, table_uuid=uuid, namespace_uuids=[], location=location))
    estate.ok(f"{POLICY}/delete", OPERATOR)
    removed = estate.ok(f"{POLICY}/describe", OPERATOR)
    estate.ok(f"/management/v1/projects/{PROJECT}/release", OPERATOR, json={})
    after = [estate.client.post(f"{POLICY}/{door}", json=declared, headers=estate.bearer(OPERATOR)) for door in ("set", "describe", "delete")]

    assert (read["set"], read["retention_days"], read["cleanup_enabled"]) == (True, 30, False)
    assert (governs["kind"], governs["id"], governs["retention_days"], governs["cleanup_enabled"]) == ("project", PROJECT, 30, False)
    assert in_a_pass is not None
    assert (in_a_pass.kind, in_a_pass.id, in_a_pass.settings.retention_days, in_a_pass.settings.cleanup_enabled) == ("project", PROJECT, 30, False)
    assert removed == {"kind": "project", "id": PROJECT, "set": False}
    assert [(answer.status_code, answer.json()["code"]) for answer in after] == [(403, 15)] * 3


def _warehouse_is_gits() -> tuple[int, int, str]:
    return (
        403,
        15,
        f"warehouse:{WAREHOUSE} is declared in git, which owns its status, deletion protection, delete profile, managed access and existence. "
        "Change its declaration in git; a door admits only the identity that reconciles it.",
    )


def _warehouse(estate: Any) -> dict[str, Any]:  # noqa: ANN401 — the conftest's GovernedCatalog
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(ROOT))
    assert read.status_code == 200, read.text
    return read.json()


@pytest.fixture
def tenant(estate: Any) -> dict[str, str]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A project alice made and administers. Answers the create body of a warehouse in it, on a bucket of the test's own."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    return {"id": WAREHOUSE, "project": PROJECT, "bucket": f"lake-{token_hex(4)}"}


def test_the_operator_makes_a_warehouse_git_declares_and_is_granted_nothing_on_it(estate: Any, tenant: dict[str, str], administered: Any) -> None:  # noqa: ANN401
    """The operator sets the warehouse's status and protection and reads them, and is refused what the warehouse holds.

    Each reconcile sends the create again. The making is announced once, a changed setting as what it was and what it is,
    and a create that changes nothing not at all.
    """
    _, announced = administered
    declared = tenant | {"managed_by": "git"}
    made = estate.client.post("/management/v1/warehouses", json=declared, headers=estate.bearer(OPERATOR))
    soft = {"mode": "soft", "grace_days": 7}
    for body in (declared, declared | {"delete_profile": soft}, declared | {"delete_profile": soft}):
        estate.ok("/management/v1/warehouses", OPERATOR, json=body)
    told = [(event.action, event.extra) for event in announced.events if event.object_id == f"warehouse:{WAREHOUSE}"]
    held = [t for t in estate.store.tuples() if t[2] == f"warehouse:{WAREHOUSE}"]
    listed = estate.client.get(f"/v1/namespace/{WAREHOUSE}/list", headers=estate.bearer(OPERATOR))
    quarantined = estate.client.post(f"/management/v1/warehouses/{WAREHOUSE}/deactivate", headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/warehouses/{WAREHOUSE}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))

    assert (made.status_code, made.json()["managed_by"]) == (200, "git"), made.text
    where = {"bucket": tenant["bucket"], "project": PROJECT}
    assert told == [
        ("warehouse_created", where),
        ("warehouse_updated", where | {"before": {"delete_profile": None}, "after": {"delete_profile": soft}}),
    ]
    assert (f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}") in held
    assert [t for t in held if t[0] == estate.person(OPERATOR)] == []
    assert (quarantined.status_code, armed.status_code) == (200, 200)
    seen = read.json()
    assert (read.status_code, seen["status"], seen["protected"], seen["managed_by"]) == (200, "deactivated", True, "git")
    assert (listed.status_code, listed.json()["code"]) == (403, 15)


def test_a_warehouse_is_marked_only_by_adopting_it_and_released_only_by_its_release(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """The operator may not even read a warehouse git does not declare.

    The release hands over the grants the operator made on it, so the estate's admin can offboard the person holding one.
    """
    stood = estate.ok("/management/v1/warehouses", ROOT, json=tenant)

    declared = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))
    managing = [
        estate.client.post(f"{MANAGED_ACCESS}/describe", headers=estate.bearer(OPERATOR)),
        estate.client.post(f"{MANAGED_ACCESS}/set", json={"enabled": True}, headers=estate.bearer(OPERATOR)),
    ]
    after_create = _warehouse(estate)
    adopted = estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git", "adopt": True})
    plain = estate.client.post("/management/v1/warehouses", json=tenant, headers=estate.bearer(ROOT))
    estate.ok(f"/management/v1/warehouse/{WAREHOUSE}/access/grant", OPERATOR, json={"user": "dex~carol", "relation": "reader"})
    released = estate.ok(f"/management/v1/warehouses/{WAREHOUSE}/release", OPERATOR, json={})
    offboarded = estate.client.delete("/management/v1/access/principals/dex~carol", headers=estate.bearer(ROOT))

    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    reached = [(answer.status_code, answer.json()["code"]) for answer in (read, *managing)]
    assert reached == [(403, 15)] * 3, "the operator reaches only what git declares"
    assert after_create == stood
    assert adopted == stood | {"managed_by": "git"}
    assert _refusal(plain) == _warehouse_is_gits()
    assert released == stood
    assert offboarded.status_code == 200, offboarded.text


def test_a_warehouse_git_declares_refuses_every_caller_but_the_operator(estate: Any, tenant: dict[str, str]) -> None:  # noqa: ANN401
    """alice administers the warehouse's project. The operator's delete takes no cascade, purge or force, and the bucket it
    leaves is alice's to purge.
    """
    estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git"})
    door = f"/management/v1/warehouses/{WAREHOUSE}"

    refused = [
        estate.client.post(f"{door}/deactivate", headers=estate.bearer(ROOT)),
        estate.client.post(f"{door}/protection", json={"protected": True}, headers=estate.bearer(ROOT)),
        estate.client.delete(door, headers=estate.bearer(ROOT)),
        estate.client.post(f"{door}/release", json={}, headers=estate.bearer(ROOT)),
    ]
    held = estate.ok(f"{MANAGED_ACCESS}/set", OPERATOR, json={"enabled": True})
    refused.append(estate.client.post(f"{MANAGED_ACCESS}/set", json={"enabled": False}, headers=estate.bearer(ROOT)))
    managed = [estate.ok(f"{MANAGED_ACCESS}/describe", reader) for reader in (OPERATOR, ROOT)]
    lifted = estate.ok(f"{MANAGED_ACCESS}/set", OPERATOR, json={"enabled": False})
    stands = _warehouse(estate)
    destroying = [estate.client.delete(door, params={flag: "true"}, headers=estate.bearer(OPERATOR)) for flag in ("cascade", "purge_bucket", "force")]
    ended = estate.client.delete(door, headers=estate.bearer(OPERATOR))
    brought_back = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    purged = estate.client.delete(door, params={"purge_bucket": "true"}, headers=estate.bearer(ROOT))

    assert [_refusal(answer) for answer in refused] == [_warehouse_is_gits()] * 5
    assert [answer["managed_access"] for answer in (held, *managed, lifted)] == [True, True, True, False]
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
    """git's mark lands between the read and the write of alice's create, so the write is judged again on the row it locks."""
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
    """Its owner can still undrop a dropped table, and deleting the warehouse would end that."""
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
    """The operator's delete stopped halfway. After the release alice's delete finishes it."""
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
        f"role:{role_id} is declared in git, which owns its description, who owns it, who is in it and its existence. Change its declaration in git; a door admits only the identity that reconciles it.",
    )


@pytest.fixture
def declared_project(estate: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The estate, with a project alice made and administers and the operator then adopted."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    return estate


def _role_tuples(estate: Any, role_id: str) -> list[tuple[str, str, str]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    return sorted(t for t in estate.store.tuples() if f"role:{role_id}" in (t[0].split("#")[0], t[2]))


def _in_it(answer: Any) -> list[str]:  # noqa: ANN401 — an httpx Response
    return [held["user"] for held in answer.json()["assignees"]]


def test_the_operator_makes_a_role_git_declares_and_fills_it_and_is_granted_nothing(declared_project: Any, caplog: pytest.LogCaptureFixture) -> None:  # noqa: ANN401
    """The operator's plain create answers as if the project did not exist. Its declared one, sent again, answers the role
    as it stands. A caller who may create the role and not declare it is recorded as refused the declaring alone, and one
    who may do neither as refused the creating alone.
    """
    estate = declared_project
    declared = {"name": "analysts", "managed_by": "git"}
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    caplog.clear()

    by_root = estate.client.post(ROLES, json=declared, headers=estate.bearer(ROOT))
    by_nobody = estate.client.post(ROLES, json=declared, headers=estate.bearer("mallory"))
    denied = [
        (r.__dict__["audit.subject"], r.__dict__["audit.relation"], r.__dict__["audit.resource"], r.__dict__.get("audit.on"))
        for r in caplog.records
        if r.name == AUDIT_LOGGER and r.__dict__["audit.outcome"] == "deny"
    ]
    plain = estate.client.post(ROLES, json={"name": "analysts"}, headers=estate.bearer(OPERATOR))
    made = estate.client.post(ROLES, json=declared, headers=estate.bearer(OPERATOR))
    role = made.json()
    filled = estate.client.put(f"{ROLES}/{role['id']}/assignees", json={"user": "dex~dave"}, headers=estate.bearer(OPERATOR))
    again = estate.client.post(ROLES, json=declared | {"description": "reads the lake"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"{ROLES}/{role['id']}", headers=estate.bearer(OPERATOR))

    assert _refusal(by_root) == (403, 15, "can_declare_roles on estate:rask is required to declare a role as git's")
    assert _refusal(by_nobody) == (404, 1, f"project not found: {PROJECT}")
    assert denied == [
        (f"dex~{ROOT}", "can_declare_roles", "estate:rask", f"project:{PROJECT}"),
        ("dex~mallory", "can_create_role", f"project:{PROJECT}", None),
    ]
    assert (plain.status_code, plain.json()["code"]) == (404, 1)
    assert (made.status_code, role["name"], role["managed_by"], role["assignees"]) == (201, "analysts", "git", [])
    assert (filled.status_code, _in_it(filled)) == (200, [estate.person("dave")])
    as_filled = role | {"description": "reads the lake", "assignees": filled.json()["assignees"]}
    assert (again.status_code, again.json()) == (200, as_filled)
    assert (read.status_code, read.json()) == (200, as_filled)
    assert _role_tuples(estate, role["id"]) == [
        (f"project:{PROJECT}", "project", f"role:{role['id']}"),
        (estate.person("dave"), "assignee", f"role:{role['id']}"),
    ]


@pytest.mark.parametrize(
    ("method", "door", "resource", "declares", "refused", "asked"),
    [
        pytest.param(
            "GET",
            f"/management/v1/projects/{PROJECT}",
            f"project:{PROJECT}",
            "can_declare_projects",
            404,
            {"any_of": f"can_list_all_projects@estate:rask,member@project:{PROJECT},can_get_metadata@project:{PROJECT}"},
            id="the-project",
        ),
        pytest.param("POST", f"{POLICY}/describe", f"project:{PROJECT}", "can_declare_projects", 403, {"relation": "can_administer"}, id="its-policy"),
        pytest.param(
            "GET",
            f"/management/v1/warehouses/{WAREHOUSE}",
            f"warehouse:{WAREHOUSE}",
            "can_declare_warehouses",
            403,
            {"relation": "can_get_metadata"},
            id="the-warehouse",
        ),
        pytest.param(
            "POST",
            f"{MANAGED_ACCESS}/describe",
            f"warehouse:{WAREHOUSE}",
            "can_declare_warehouses",
            403,
            {"relation": "can_get_metadata"},
            id="its-managed-access",
        ),
        pytest.param("GET", f"{ROLES}/ROLE", "role:ROLE", "can_declare_roles", 404, {"relation": "can_read"}, id="the-role"),
    ],
)
def test_a_read_of_what_git_declares_is_recorded_once_as_what_admitted_or_refused_it(  # noqa: PLR0913 — the case
    declared_project: Any,  # noqa: ANN401
    caplog: pytest.LogCaptureFixture,
    method: str,
    door: str,
    resource: str,
    declares: str,
    refused: int,
    asked: dict[str, str],
) -> None:
    """The operator holds no right on the object itself, which is no refusal. mallory holds nothing at all."""
    estate = declared_project
    estate.ok("/management/v1/warehouses", OPERATOR, json={"id": WAREHOUSE, "project": PROJECT, "bucket": f"lake-{token_hex(4)}", "managed_by": "git"})
    role = estate.client.post(ROLES, json={"name": "analysts", "managed_by": "git"}, headers=estate.bearer(OPERATOR)).json()["id"]
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)

    def read(reader: str) -> tuple[int, list[dict[str, str]]]:
        """The answer's status, and what each of the read's authorization records names."""
        caplog.clear()
        answer = estate.client.request(method, door.replace("ROLE", role), headers=estate.bearer(reader))
        trail = [{key.removeprefix("audit."): value for key, value in r.__dict__.items()} for r in caplog.records if r.name == AUDIT_LOGGER]
        named = ("outcome", "resource", "relation", "any_of")
        return answer.status_code, [{key: record[key] for key in named if key in record} for record in trail if record["action"] == "authz"]

    assert read(OPERATOR) == (200, [{"outcome": "allow", "resource": "estate:rask", "relation": declares}])
    assert read("mallory") == (refused, [{"outcome": "deny", "resource": resource.replace("ROLE", role)} | asked])


def test_a_role_is_marked_only_by_adopting_it_and_released_only_by_its_release(declared_project: Any) -> None:  # noqa: ANN401
    """Before it adopts the role and after it releases it, the operator may not read, fill or delete it.

    An adopted role keeps whoever is in it and takes the declaration's description, here none.
    """
    estate = declared_project
    stood = estate.client.post(ROLES, json={"name": "analysts", "description": "reads the lake"}, headers=estate.bearer(ROOT)).json()
    role, assignees = f"{ROLES}/{stood['id']}", f"{ROLES}/{stood['id']}/assignees"
    filled = estate.client.put(assignees, json={"user": "dex~dave"}, headers=estate.bearer(ROOT))
    assert _in_it(filled) == [estate.person("dave")]
    as_made = stood | {"assignees": filled.json()["assignees"]}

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
    assert (refilled.status_code, _in_it(refilled)) == (200, sorted([estate.person("dave"), estate.person("erin")]))


def test_a_role_git_declares_refuses_every_caller_but_the_operator(declared_project: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project. She still reads the role and grants to it."""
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
    assert (stands.status_code, _in_it(stands), stands.json()["managed_by"]) == (200, [estate.person("dave")], "git")
    assert (ended.status_code, ended.json()["tuples_revoked"]) == (200, 2)
    assert _role_tuples(estate, made["id"]) == []


def test_the_operator_fills_a_role_that_administers_a_project_and_may_not_empty_it(declared_project: Any) -> None:  # noqa: ANN401
    """The role is the project's only administrator, so nobody may remove the last person in it. The operator may not put
    itself in it.
    """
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
    assert (second.status_code, _in_it(second)) == (200, sorted([estate.person("dave"), estate.person("erin")]))
    assert [(answer.status_code, answer.json().get("code")) for answer in emptied] == [(200, None), (409, 14)]


def test_nobody_but_the_operator_decides_who_a_declared_role_reaches_or_whether_it_stands(estate: Any) -> None:  # noqa: ANN401
    """A declared role lives in a declared project and holds only declared roles.

    Otherwise the admin of an undeclared project could delete it, and whoever fills an undeclared role would fill it too.
    """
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
    assert (nested.status_code, _in_it(nested)) == (200, [f"role:{helpers}#assignee"])
    assert (releasing_the_nested.status_code, releasing_the_nested.json()["holds"]) == (409, [f"role:{analysts}"])
    assert (releasing_the_project.status_code, releasing_the_project.json()["holds"]) == (409, [f"role:{analysts}", f"role:{helpers}"])
    assert _project(estate, ROOT)["managed_by"] == "git"


def test_a_role_whose_create_is_refused_part_way_is_not_made(
    declared_project: Any,  # noqa: ANN401 — the conftest's GovernedCatalog
    administered: Any,  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter double
    catalog_database: Any,  # noqa: ANN401 — the root conftest's PostgresDatabase
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First OpenFGA takes the role's tuples and does not answer the read after them. Then the project's release lands between
    a declared create's read of the project and its write of the role."""
    estate, (_, announced) = declared_project, administered
    read_named, read_object_tuples = roles.read_named, fga_reads.read_object_tuples

    async def no_answer_about_a_role(client: Any, obj: str, **kwargs: Any) -> Any:  # noqa: ANN401 — the read's own arguments and answer
        if obj.startswith("role:"):
            raise ServiceUnavailableError("OpenFGA did not answer")
        return await read_object_tuples(client, obj, **kwargs)

    with monkeypatch.context() as outage:
        outage.setattr(fga_reads, "read_object_tuples", no_answer_about_a_role)
        unanswered = estate.client.post(ROLES, json={"name": "analysts"}, headers=estate.bearer(ROOT))

    assert unanswered.status_code == 503, unanswered.text
    listed = [role["name"] for role in estate.client.get(ROLES, headers=estate.bearer(ROOT)).json()["roles"]]
    assert (listed, [event.action for event in announced.events if event.object_type == "role"]) == ([], [])
    assert [t for t in estate.store.tuples() if t[2].startswith("role:")] == []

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
    """The adopt does not look at what a role holds when git already declares it. If the role is released before the adopt
    writes its mark, that judgement is out of date and nothing is marked.
    """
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


#: The four doors the operator grants at.
MEMBERS = f"/management/v1/projects/{PROJECT}/members"
ON_PROJECT, ON_WAREHOUSE, ON_NAMESPACE = (
    f"/management/v1/projects/{PROJECT}/access",
    f"/management/v1/warehouse/{WAREHOUSE}/access",
    f"/management/v1/namespace/{NAMESPACE}/access",
)


@pytest.fixture
def lake(estate: Any) -> Any:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice's project, bob's warehouse in it, and a namespace with one table. The operator holds nothing on any of them."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.serve_warehouse({"id": WAREHOUSE, "project": PROJECT})
    estate.store.write((f"project:{PROJECT}", "project", f"warehouse:{WAREHOUSE}"), (estate.person("bob"), "owner", f"warehouse:{WAREHOUSE}"))
    estate.ok(f"/v1/namespace/{NAMESPACE}/create", "bob", json={})
    estate.create_table("bob", TABLE)
    return estate


def _held_by(estate: Any, person: str) -> set[tuple[str, str]]:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Each `(relation, object)` a tuple of the store names `person` in, a namespace by its name."""
    namespace = f"namespace:{estate.uuid('namespace', NAMESPACE, 'bob')}"
    return {(relation, NAMESPACE if obj == namespace else obj) for user, relation, obj in estate.store.tuples() if user == estate.person(person)}


def test_the_operator_grants_and_revokes_a_rung_on_a_project_a_warehouse_and_a_namespace(lake: Any) -> None:  # noqa: ANN401
    """The operator holds nothing on any of the three. In the member list its own grants are marked as git's.

    It may not grant to itself, nor on a table or the estate's own warehouse.
    """
    operator, carol = lake.bearer(OPERATOR), {"user": "dex~carol"}
    on_the_project = ("decider", "security_admin", "role_creator")
    rungs = [*((ON_PROJECT, rung) for rung in on_the_project), (ON_WAREHOUSE, "reader"), (ON_NAMESPACE, "writer"), (ON_NAMESPACE, "tagger")]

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

    assert {answer.status_code for answer in (*granted, *revoked)} == {200}, [answer.text for answer in (*granted, *revoked)]
    assert [answer.json()["changed"] for answer in (*granted[:-1], again, *revoked[:-1])] == [True] * len(rungs) + [False] + [True] * len(rungs)
    on_project = {(rung, f"project:{PROJECT}") for rung in (*on_the_project, "member")}
    assert held == {*on_project, ("reader", f"warehouse:{WAREHOUSE}"), ("writer", NAMESPACE), ("tagger", NAMESPACE)}
    assert members.status_code == 200, members.text
    assert {(m["user"], m["relation"], m["managed_by"]) for m in members.json()["members"]} == {
        (f"user:dex~{ROOT}", "admin", "self"),
        ("user:dex~carol", "member", "git"),
    }
    refused = [(answer.status_code, answer.json()["code"]) for answer in (*itself, on_a_table, the_estates, absent)]
    assert refused == [(403, 15)] * 4 + [(404, 1)]
    assert (_held_by(lake, "carol"), _held_by(lake, OPERATOR)) == (set(), {("operator", "estate:rask")})


@pytest.mark.parametrize("stands", [pytest.param(True, id="the-name-stands-again"), pytest.param(False, id="nothing-has-the-name")])
def test_the_operator_takes_back_a_rung_on_every_namespace_its_name_led_to(estate: Any, administered: Any, tenant: dict[str, str], stands: bool) -> None:  # noqa: ANN401, FBT001
    """Dropped namespaces of the name are included, since an undrop would bring the grant back. Each revoke is announced."""
    _, announced = administered
    estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git"} | {"delete_profile": {"mode": "soft", "grace_days": 7}})
    door, reader = f"/management/v1/namespace/{NAMESPACE}/access", {"user": "dex~carol", "relation": "reader"}
    made = []
    for dropped in (True, not stands):
        estate.ok(f"/v1/namespace/{NAMESPACE}/create", ROOT, json={})
        made.append(f"namespace:{estate.uuid('namespace', NAMESPACE, ROOT)}")
        estate.ok(f"{door}/grant", OPERATOR, json=reader)
        if dropped:
            estate.ok(f"/v1/namespace/{NAMESPACE}/drop", ROOT, json={"behavior": "Cascade"})
    assert {obj for user, _, obj in estate.store.tuples() if user == estate.person("carol")} == set(made), "a drop took the grant"

    taken = estate.client.post(f"{door}/revoke", json=reader, headers=estate.bearer(OPERATOR))

    assert (taken.status_code, taken.json().get("changed")) == (200, True), taken.text
    assert estate.person("carol") not in {user for user, _, _ in estate.store.tuples()}
    assert sorted(event.object_id for event in announced.events if event.action == "grant_revoked") == sorted(made)


def test_the_operator_reads_the_rungs_it_granted_and_which_still_stand(lake: Any) -> None:  # noqa: ANN401
    """The list says of each grant whether OpenFGA still holds it and whether the operator wrote it.

    alice deleted one at the raw tuple door, so it is listed as not held. erin's and dave's were already granted at a door
    when the operator asked for them, so they are listed as not written by it, and its revoke leaves them standing.
    frank's was never asked for and is not listed.
    """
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

    def dated(answer: dict[str, Any]) -> dict[str, Any]:
        """The answer without the times, once each grant that is held, and no other, has one."""
        assert [grant["since"] is not None for grant in answer["grants"]] == [grant["held"] for grant in answer["grants"]], answer
        return {"grants": [{key: value for key, value in grant.items() if key != "since"} for grant in answer["grants"]]}

    assert [answer.status_code for answer in declared] == [200] * 3, [answer.text for answer in declared]
    assert [dated(answer.json()) for answer in declared] == [
        {"grants": [git("dex~carol", "decider"), git("dex~dave", "member", written=False)]},
        {"grants": [git("dex~carol", "reader"), git("dex~erin", "reader", written=False)]},
        {"grants": [git("dex~carol", "writer", held=False)]},
    ]
    assert (refused.status_code, refused.json()["code"]) == (403, 15), refused.text
    assert (let_go.status_code, let_go.json()["changed"]) == (200, False), let_go.text
    assert ("reader", f"warehouse:{WAREHOUSE}") in _held_by(lake, "erin")
    assert ("member", f"project:{PROJECT}") in _held_by(lake, "dave")
    assert [dated(answer) for answer in after] == [{"grants": [git("dex~carol", "decider")]}, {"grants": [git("dex~carol", "reader")]}]

    # gina's grant is recorded as not written by the operator, then deleted at the raw tuple door. The operator's next ask
    # writes it, so the record says written and the operator's revoke removes it.
    gina = {"user": "dex~gina", "relation": "reader"}
    lake.ok(f"{ON_WAREHOUSE}/grant", "bob", json=gina)
    lake.ok(f"{ON_WAREHOUSE}/grant", OPERATOR, json=gina)
    raw = {"user": "user:dex~gina", "relation": "reader", "object": f"warehouse:{WAREHOUSE}"}
    lake.client.request("DELETE", "/management/v1/access/tuples", json=raw, headers=lake.bearer(ROOT)).raise_for_status()
    written = lake.client.post(f"{ON_WAREHOUSE}/grant", json=gina, headers=operator)
    listed = lake.client.get(f"{ON_WAREHOUSE}/declared", headers=operator).json()
    taken_back = lake.client.post(f"{ON_WAREHOUSE}/revoke", json=gina, headers=operator)
    assert (written.json()["changed"], dated(listed)) == (True, {"grants": [git("dex~carol", "reader"), git("dex~gina", "reader")]}), written.text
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
    """Being able to grant to others gives the operator no way into a tenant's data."""
    before = sorted(lake.store.tuples())

    answer = lake.client.request(method, door, json=body, headers=lake.bearer(OPERATOR))

    assert (answer.status_code, answer.json()["code"]) == (403, 15), answer.text
    assert sorted(lake.store.tuples()) == before


def test_the_operator_may_not_take_a_projects_last_administrator(lake: Any) -> None:  # noqa: ANN401
    """dave is the project's only administrator once alice leaves."""
    operator, dave = lake.bearer(OPERATOR), {"user": "dex~dave", "relation": "admin"}
    assert lake.client.put(MEMBERS, json=dave, headers=operator).status_code == 200
    assert lake.client.request("DELETE", MEMBERS, json={"user": f"dex~{ROOT}", "relation": "admin"}, headers=lake.bearer("dave")).status_code == 200

    refused = lake.client.request("DELETE", MEMBERS, json=dave, headers=operator)

    assert (refused.status_code, refused.json()["code"]) == (409, 14), refused.text
    assert ("admin", f"project:{PROJECT}") in _held_by(lake, "dave")
