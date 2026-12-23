"""A project admin manages a role end to end, and a grant to the role reaches its assignees.

root owns the estate, alice is the admin of the project `acme`, and alice owns the namespace `lake` in its warehouse.
Nobody may assign themself a role, since a grant may not raise its granter's own access.
"""

import asyncio
import itertools
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import httpx2
import psycopg
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import roles, subject_tuples
from lakehouse.governed import fga_writes
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from tests.postgres_server import PostgresDatabase


#: The Lance Namespace spec's error codes a stock client reads.
NAMESPACE_ALREADY_EXISTS, NAMESPACE_NOT_FOUND, INVALID_INPUT, CONCURRENT_MODIFICATION, PERMISSION_DENIED = 2, 1, 13, 14, 15
ROLES = "/management/v1/projects/acme/roles"


def _status(response: httpx2.Response, status: int, code: int | None = None) -> httpx2.Response:
    assert response.status_code == status, response.text
    if code is not None:
        assert response.json()["code"] == code, response.text
    return response


def _users(holders: list[dict[str, str]]) -> list[str]:
    return [holder["user"] for holder in holders]


def test_a_project_admin_manages_a_role_and_its_grant_reaches_its_assignees(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    catalog = governed_catalog
    alice, dave = catalog.bearer("alice"), catalog.bearer("dave")
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=catalog.bearer("root")), 200)
    _status(catalog.client.put("/management/v1/projects/acme/members", json={"user": "dex~alice", "relation": "admin"}, headers=catalog.bearer("root")), 200)
    catalog.serve_warehouse({"id": "acme-wh", "project": "acme"})
    catalog.store.write(("project:acme", "project", "warehouse:acme-wh"))
    _status(catalog.client.post("/v1/namespace/acme-wh$lake/create", json={}, headers=alice), 200)

    # Postgres cannot store a NUL.
    _status(catalog.client.post(ROLES, json={"name": "ana\u0000lysts"}, headers=alice), 400, INVALID_INPUT)
    _status(catalog.client.post(ROLES, json={"name": "analysts", "description": "reads\u0000the lake"}, headers=alice), 400, INVALID_INPUT)
    # A role is made under a name every reader is shown as it is written, as a table is.
    _status(catalog.client.post(ROLES, json={"name": "ana\u200blysts"}, headers=alice), 400, INVALID_INPUT)
    role = _status(catalog.client.post(ROLES, json={"name": "analysts", "description": "reads the lake"}, headers=alice), 201).json()
    assignees, member = f"{ROLES}/{role['id']}/assignees", f"role:{role['id']}#assignee"

    _status(catalog.client.post(ROLES, json={"name": "analysts"}, headers=alice), 409, NAMESPACE_ALREADY_EXISTS)
    assert [listed["name"] for listed in _status(catalog.client.get(ROLES, headers=alice), 200).json()["roles"]] == ["analysts"]
    _status(catalog.client.get(ROLES, headers=dave), 404, NAMESPACE_NOT_FOUND)
    # alice may manage the role, and still finds it only under its own project.
    _status(catalog.client.get(f"/management/v1/projects/beta/roles/{role['id']}", headers=alice), 404, NAMESPACE_NOT_FOUND)
    _status(catalog.client.put(assignees, json={"user": "dex~alice"}, headers=alice), 403, PERMISSION_DENIED)
    elsewhere = f"role:{uuid.uuid4()}"
    catalog.store.write(("project:beta", "project", elsewhere))
    _status(catalog.client.put(assignees, json={"user": f"{elsewhere}#assignee"}, headers=alice), 400, INVALID_INPUT)

    assert _users(_status(catalog.client.put(assignees, json={"user": "dex~dave"}, headers=alice), 200).json()["assignees"]) == [catalog.person("dave")]
    _status(catalog.client.post("/management/v1/namespace/acme-wh$lake/access/grant", json={"user": member, "relation": "reader"}, headers=alice), 200)
    _status(catalog.client.post("/v1/namespace/acme-wh$lake/describe", json={}, headers=dave), 200)

    assert _status(catalog.client.request("DELETE", assignees, json={"user": "dex~dave"}, headers=alice), 200).json()["assignees"] == []
    _status(catalog.client.post("/v1/namespace/acme-wh$lake/describe", json={}, headers=dave), 403, PERMISSION_DENIED)

    _status(catalog.client.put(assignees, json={"user": "dex~dave"}, headers=alice), 200)
    deleted = _status(catalog.client.delete(f"{ROLES}/{role['id']}", headers=alice), 200).json()
    # dave's assignment, the role's grant on `lake`, alice's ownership of the role and the role's project.
    assert deleted["tuples_revoked"] == 4, deleted
    _status(catalog.client.post("/v1/namespace/acme-wh$lake/describe", json={}, headers=dave), 403, PERMISSION_DENIED)
    _status(catalog.client.get(f"{ROLES}/{role['id']}", headers=alice), 404, NAMESPACE_NOT_FOUND)
    # The deleted role is granted nothing more, on a namespace or as a member of the project, and a revoke still names it.
    on_lake, to_nobody = "/management/v1/namespace/acme-wh$lake/access", {"user": member, "relation": "reader"}
    _status(catalog.client.post(f"{on_lake}/grant", json=to_nobody, headers=alice), 400, INVALID_INPUT)
    _status(catalog.client.put("/management/v1/projects/acme/members", json={"user": member, "relation": "member"}, headers=alice), 400, INVALID_INPUT)
    assert _status(catalog.client.post(f"{on_lake}/revoke", json=to_nobody, headers=alice), 200).json()["changed"] is False
    assert not [t for t in catalog.store.tuples() if f"role:{role['id']}" in (t[0].split("#")[0], t[2])], "a tuple of the deleted role survived"


def test_a_roles_owner_fills_and_empties_it_and_may_do_nothing_else_to_it(administered: Any, catalog_database: PostgresDatabase) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter
    """alice administers acme, makes the role `analysts` and makes olga an owner of it. olga puts others in it, never olga,
    and does not describe it, say who else owns it, delete it or fill another role. An owner fills nothing while git declares
    the role, and an offboarding ends the ownership."""
    catalog, announced = administered
    alice, olga, root = catalog.bearer("alice"), catalog.bearer("olga"), catalog.bearer("root")
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    members = "/management/v1/projects/acme/members"
    _status(catalog.client.put(members, json={"user": "dex~alice", "relation": "admin"}, headers=root), 200)
    made = _status(catalog.client.post(ROLES, json={"name": "analysts"}, headers=alice), 201).json()
    other = _status(catalog.client.post(ROLES, json={"name": "auditors"}, headers=alice), 201).json()["id"]
    role, everyone_in = f"{ROLES}/{made['id']}", f"role:{made['id']}#assignee"
    assert (_users(made["owners"]), made["assignees"]) == ([catalog.person("alice")], [])

    def ask(method: str, path: str, who: dict[str, str], user: str) -> httpx2.Response:
        return catalog.client.request(method, path, json={"user": user}, headers=who)

    _status(catalog.client.get(role, headers=olga), 404, NAMESPACE_NOT_FOUND)
    for nobody in ("user:*", everyone_in, "kubernetes~system:serviceaccount:jobs:loader"):
        _status(ask("PUT", f"{role}/owners", alice, nobody), 400, INVALID_INPUT)
    before = len(announced.events)
    given, again = (_status(ask("PUT", f"{role}/owners", alice, "dex~olga"), 200).json()["owners"] for _ in range(2))
    assert (_users(given), given[0], again) == ([catalog.person("alice"), catalog.person("olga")], made["owners"][0], given)
    assert datetime.fromisoformat(given[0]["since"]) < datetime.fromisoformat(given[1]["since"])

    assert _users(_status(ask("PUT", f"{role}/assignees", olga, "dex~dave"), 200).json()["assignees"]) == [catalog.person("dave")]
    assert _status(ask("DELETE", f"{role}/assignees", olga, "dex~dave"), 200).json()["assignees"] == []
    assert [(e.action, e.extra) for e in announced.events[before:]] == [
        ("grant_added", {"relation": "owner", "subject": catalog.person("olga"), "project": "acme"}),
        ("grant_added", {"relation": "assignee", "subject": catalog.person("dave"), "project": "acme"}),
        ("grant_revoked", {"relation": "assignee", "subject": catalog.person("dave"), "project": "acme"}),
    ]
    _status(ask("PUT", f"{role}/assignees", olga, "dex~olga"), 403, PERMISSION_DENIED)
    standing = sorted(catalog.store.tuples())
    refused = [
        ask("PUT", f"{role}/owners", olga, "dex~dave"),
        ask("DELETE", f"{role}/owners", olga, "dex~alice"),
        catalog.client.put(f"{role}/description", json={"description": "olga's"}, headers=olga),
        catalog.client.post(f"{role}/release", headers=olga),
        catalog.client.delete(role, headers=olga),
        ask("PUT", f"{ROLES}/{other}/assignees", olga, "dex~dave"),
        catalog.client.post(ROLES, json={"name": "olgas"}, headers=olga),
        catalog.client.get(ROLES, headers=olga),
    ]
    assert [(r.status_code, r.json()["code"]) for r in refused] == [(404, NAMESPACE_NOT_FOUND)] * len(refused), [r.text for r in refused]
    assert sorted(catalog.store.tuples()) == standing, "a refused change wrote or removed a tuple"

    # Filling a role hands out what the role, or one it is in, holds on acme. What only acme's admin grants is not olga's to give.
    _status(catalog.client.put(members, json={"user": everyone_in, "relation": "admin"}, headers=root), 200)
    _status(ask("PUT", f"{role}/assignees", olga, "dex~dave"), 404, NAMESPACE_NOT_FOUND)
    _status(catalog.client.request("DELETE", members, json={"user": everyone_in, "relation": "admin"}, headers=root), 200)
    outer = _status(catalog.client.post(ROLES, json={"name": "stewards"}, headers=alice), 201).json()["id"]
    _status(ask("PUT", f"{ROLES}/{outer}/assignees", alice, everyone_in), 200)
    in_acme = "/management/v1/projects/acme/access"
    for holder, rung in ((everyone_in, "security_admin"), (f"role:{outer}#assignee", "role_creator")):
        _status(catalog.client.post(f"{in_acme}/grant", json={"user": holder, "relation": rung}, headers=alice), 200)
        standing = sorted(catalog.store.tuples())
        _status(ask("PUT", f"{role}/assignees", olga, "dex~erin"), 404, NAMESPACE_NOT_FOUND)
        assert sorted(catalog.store.tuples()) == standing, f"filling a role that holds {rung} wrote a tuple"
        _status(ask("PUT", f"{role}/assignees", alice, "dex~erin"), 200)
        _status(ask("DELETE", f"{role}/assignees", olga, "dex~erin"), 200)
        _status(catalog.client.post(f"{in_acme}/revoke", json={"user": holder, "relation": rung}, headers=alice), 200)
    _status(catalog.client.put(members, json={"user": everyone_in, "relation": "member"}, headers=alice), 200)
    _status(ask("PUT", f"{role}/assignees", olga, "dex~erin"), 200)
    with psycopg.connect(catalog_database.url) as database:
        database.execute("UPDATE rask.roles SET managed_by = 'git' WHERE id = %s", (made["id"],))
    _status(ask("PUT", f"{role}/assignees", olga, "dex~dave"), 403, PERMISSION_DENIED)
    with psycopg.connect(catalog_database.url) as database:
        database.execute("UPDATE rask.roles SET managed_by = NULL WHERE id = %s", (made["id"],))

    assert _status(ask("DELETE", f"{role}/owners", alice, "dex~alice"), 200).json()["owners"] == given[1:]
    disowned = announced.events[-1]
    assert (disowned.action, disowned.extra) == ("grant_revoked", {"relation": "owner", "subject": catalog.person("alice"), "project": "acme"})
    # alice may still say who owns the role, and may not take ownership, which would outlast alice's rung on the project.
    _status(ask("PUT", f"{role}/owners", alice, "dex~alice"), 403, PERMISSION_DENIED)
    _status(catalog.client.delete("/management/v1/access/principals/dex~olga", headers=root), 200)
    assert _status(catalog.client.get(role, headers=alice), 200).json()["owners"] == []


def test_a_roles_description_changes_and_its_grants_stay(administered: Any, catalog_database: PostgresDatabase) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog and its control emitter
    """A description sent again as it stands announces nothing, and one git declares is changed in git."""
    catalog, announced = administered
    root = catalog.bearer("root")
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    made = _status(catalog.client.post(ROLES, json={"name": "analysts", "description": "reads"}, headers=root), 201).json()
    described = f"{ROLES}/{made['id']}/description"
    held, before = sorted(catalog.store.tuples()), len(announced.events)

    answers = [_status(catalog.client.put(described, json={"description": text}, headers=root), 200).json() for text in ("writes", "writes", None)]

    assert [answer["description"] for answer in answers] == ["writes", "writes", None]
    assert answers[0] == {**made, "description": "writes"}
    assert [(e.action, e.object_id, e.extra) for e in announced.events[before:]] == [
        ("role_updated", f"role:{made['id']}", {"project": "acme", "name": "analysts", "before": was, "after": now})
        for was, now in (("reads", "writes"), ("writes", None))
    ]
    assert sorted(catalog.store.tuples()) == held
    _status(catalog.client.put(described, json={}, headers=root), 400, INVALID_INPUT)
    with psycopg.connect(catalog_database.url) as database:
        database.execute("UPDATE rask.roles SET managed_by = 'git' WHERE id = %s", (made["id"],))
    _status(catalog.client.put(described, json={"description": "mine"}, headers=root), 403, PERMISSION_DENIED)


def test_roles_nest_only_as_deep_as_the_store_resolves_at_the_deepest_namespace(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """A chain of ten roles, granted on the deepest namespace a door makes, is the longest path a check walks. Past OpenFGA's
    depth limit every check through the chain would answer 503. Each role here also holds the last one directly, which
    shortens nothing, because a check walks every way through the roles."""
    catalog = governed_catalog
    root, dave = catalog.bearer("root"), catalog.bearer("dave")
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    catalog.serve_warehouse({"id": "acme-wh", "project": "acme"})
    catalog.store.write(("project:acme", "project", "warehouse:acme-wh"))
    names = ["acme-wh"]
    for level in range(1, 8):
        names.append(f"{names[-1]}$n{level}")
        _status(catalog.client.post(f"/v1/namespace/{names[-1]}/create", json={}, headers=root), 200)
    made = [_status(catalog.client.post(ROLES, json={"name": f"r{n}"}, headers=root), 201).json()["id"] for n in range(12)]
    chain, (eleventh, twelfth) = made[:10], made[10:]

    def nest(inner: str, outer: str) -> httpx2.Response:
        return catalog.client.put(f"{ROLES}/{outer}/assignees", json={"user": f"role:{inner}#assignee"}, headers=root)

    for outer, inner in itertools.pairwise(chain):
        _status(nest(inner, outer), 200)
    for outer in chain[:-2]:
        _status(nest(chain[-1], outer), 200)
    _status(nest(twelfth, eleventh), 200)
    refused = [nest(eleventh, chain[-1]), nest(chain[0], twelfth), nest(eleventh, twelfth)]
    assert [(answer.status_code, answer.json().get("code")) for answer in refused] == [(400, INVALID_INPUT)] * 3, [answer.text for answer in refused]

    _status(catalog.client.put(f"{ROLES}/{chain[-1]}/assignees", json={"user": "dex~dave"}, headers=root), 200)
    _status(
        catalog.client.post(
            f"/management/v1/namespace/{names[-1]}/access/grant", json={"user": f"role:{chain[0]}#assignee", "relation": "reader"}, headers=root
        ),
        200,
    )
    _status(catalog.client.post("/management/v1/warehouse/acme-wh/access/my-permissions", headers=dave), 200)


def test_a_role_nested_beneath_an_admin_role_is_filled_and_emptied_as_the_admin_role_is(governed_catalog: Any) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The role `admins` holds acme's `admin` and reaches alice through `leads` and `oncall`.

    Filling, emptying or ending any role of that chain makes or unmakes an admin, so grace, a security admin, may do none
    of it. No door takes away the last person the project's `admin` reaches.
    """
    catalog = governed_catalog
    root, alice, grace = catalog.bearer("root"), catalog.bearer("alice"), catalog.bearer("grace")
    members, offboard = "/management/v1/projects/acme/members", "/management/v1/access/principals/dex~alice"
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    made = {
        name: _status(catalog.client.post(ROLES, json={"name": name}, headers=root), 201).json()["id"]
        for name in ("admins", "leads", "oncall", "empty", "staff", "analysts")
    }
    assignees = {name: f"{ROLES}/{role_id}/assignees" for name, role_id in made.items()}
    everyone_in = {name: f"role:{role_id}#assignee" for name, role_id in made.items()}
    _status(catalog.client.put(assignees["admins"], json={"user": everyone_in["leads"]}, headers=root), 200)
    _status(catalog.client.put(assignees["leads"], json={"user": everyone_in["oncall"]}, headers=root), 200)
    _status(catalog.client.put(assignees["oncall"], json={"user": "dex~alice"}, headers=root), 200)
    for admin in ("admins", "empty"):
        _status(catalog.client.put(members, json={"user": everyone_in[admin], "relation": "admin"}, headers=root), 200)
    _status(catalog.client.request("DELETE", members, json={"user": "dex~root", "relation": "admin"}, headers=alice), 200)
    catalog.store.write((catalog.person("grace"), "security_admin", "project:acme"))
    before = sorted(catalog.store.tuples())

    for role in ("oncall", "admins"):
        _status(catalog.client.put(assignees[role], json={"user": "dex~dave"}, headers=grace), 404, NAMESPACE_NOT_FOUND)
    _status(catalog.client.request("DELETE", assignees["oncall"], json={"user": "dex~alice"}, headers=grace), 404, NAMESPACE_NOT_FOUND)
    _status(catalog.client.delete(f"{ROLES}/{made['oncall']}", headers=grace), 404, NAMESPACE_NOT_FOUND)
    _status(catalog.client.request("DELETE", assignees["oncall"], json={"user": "dex~alice"}, headers=alice), 409, CONCURRENT_MODIFICATION)
    _status(catalog.client.request("DELETE", assignees["admins"], json={"user": everyone_in["leads"]}, headers=alice), 409, CONCURRENT_MODIFICATION)
    for role in ("oncall", "leads", "admins"):
        _status(catalog.client.delete(f"{ROLES}/{made[role]}", headers=alice), 409, CONCURRENT_MODIFICATION)
    _status(catalog.client.delete(offboard, headers=root), 409, CONCURRENT_MODIFICATION)
    assert sorted(catalog.store.tuples()) == before, "a refused change wrote or removed a tuple"

    _status(catalog.client.put(assignees["staff"], json={"user": everyone_in["analysts"]}, headers=grace), 200)
    _status(catalog.client.put(assignees["analysts"], json={"user": "dex~dave"}, headers=grace), 200)
    assert _status(catalog.client.request("DELETE", assignees["analysts"], json={"user": "dex~dave"}, headers=grace), 200).json()["assignees"] == []

    _status(catalog.client.put(members, json={"user": "dex~bob", "relation": "admin"}, headers=alice), 200)
    _status(catalog.client.request("DELETE", assignees["oncall"], json={"user": "dex~alice"}, headers=catalog.bearer("bob")), 200)
    _status(
        catalog.client.request("DELETE", members, json={"user": "dex~bob", "relation": "admin"}, headers=catalog.bearer("bob")), 409, CONCURRENT_MODIFICATION
    )

    _status(catalog.client.delete("/management/v1/projects/acme", headers=catalog.bearer("bob")), 200)
    ended = {"project:acme", *(f"role:{role_id}" for role_id in made.values())}
    assert not [t for t in catalog.store.tuples() if {t[0].split("#")[0], t[2]} & ended], "a tuple of the project or its roles survived it"


def test_an_unassignment_and_an_admin_revoke_at_once_leave_the_project_administered(governed_catalog: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """alice administers acme through the role `admins` and bob directly, and each removes the other at once. Both removals
    move the project's `admin_revision` in their own Write, so OpenFGA commits only one."""
    catalog = governed_catalog
    root, members = catalog.bearer("root"), "/management/v1/projects/acme/members"
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    role = _status(catalog.client.post(ROLES, json={"name": "admins"}, headers=root), 201).json()
    assignees = f"{ROLES}/{role['id']}/assignees"
    _status(catalog.client.put(assignees, json={"user": "dex~alice"}, headers=root), 200)
    for user in (f"role:{role['id']}#assignee", "dex~bob"):
        _status(catalog.client.put(members, json={"user": user, "relation": "admin"}, headers=root), 200)
    _status(catalog.client.request("DELETE", members, json={"user": "dex~root", "relation": "admin"}, headers=catalog.bearer("bob")), 200)
    commit, judged, meeting = fga_writes.commit_unless_changed, [], asyncio.Barrier(2)

    async def commit_once_both_judged(client: Any, **change: Any) -> bool:  # noqa: ANN401 — fga_writes.commit_unless_changed's signature
        if len(judged) < 2:
            judged.append(change)
            await asyncio.wait_for(meeting.wait(), timeout=10)
        return await commit(client, **change)

    monkeypatch.setattr(fga_writes, "commit_unless_changed", commit_once_both_judged)
    removals = [
        ("alice", members, {"user": "dex~bob", "relation": "admin"}),
        ("bob", assignees, {"user": "dex~alice"}),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda removal: catalog.client.request("DELETE", removal[1], json=removal[2], headers=catalog.bearer(removal[0])), removals))

    # The loser judges again on what the winner left: alice finds herself the last administrator (409), and bob finds
    # himself no admin, so the role answers him as a role he may not fill (404).
    refused = {"alice": (409, CONCURRENT_MODIFICATION), "bob": (404, NAMESPACE_NOT_FOUND)}
    (winner,) = [caller for (caller, _, _), answer in zip(removals, answers, strict=True) if answer.status_code == 200]
    (loser,) = {"alice", "bob"} - {winner}
    assert [(a.status_code, a.json().get("code")) for a in answers if a.status_code != 200] == [refused[loser]], [a.text for a in answers]
    _status(catalog.client.get(members, headers=catalog.bearer(winner)), 200)


def test_two_assignments_at_once_never_leave_two_roles_holding_each_other(governed_catalog: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """Neither assignment closes a ring by what it read. Both move the revision of the roles' project, so OpenFGA commits one,
    and the other is judged again and refused."""
    catalog = governed_catalog
    root = catalog.bearer("root")
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    first, second = (_status(catalog.client.post(ROLES, json={"name": name}, headers=root), 201).json()["id"] for name in ("first", "second"))
    commit, judged, meeting = fga_writes.commit_unless_changed, [], asyncio.Barrier(2)

    async def commit_once_both_judged(client: Any, **change: Any) -> bool:  # noqa: ANN401 — fga_writes.commit_unless_changed's signature
        if len(judged) < 2:
            judged.append(change)
            await asyncio.wait_for(meeting.wait(), timeout=10)
        return await commit(client, **change)

    monkeypatch.setattr(fga_writes, "commit_unless_changed", commit_once_both_judged)

    def nest(inner: str, outer: str) -> httpx2.Response:
        return catalog.client.put(f"{ROLES}/{outer}/assignees", json={"user": f"role:{inner}#assignee"}, headers=root)

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(nest, (first, second), (second, first)))

    assert sorted((answer.status_code, answer.json().get("code")) for answer in answers if answer.status_code != 200) == [(400, INVALID_INPUT)], [
        answer.text for answer in answers
    ]
    assert len([t for t in catalog.store.tuples() if t[1] == "assignee"]) == 1


def test_a_role_made_an_admin_while_it_is_ended_is_emptied_only_by_who_may_unmake_admins(governed_catalog: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """grace, a security admin, ends `staff`, which administers nothing when she starts. acme's `admin` is granted to it after
    its grants are revoked and before its assignees are withdrawn, so withdrawing dave would unmake an administrator."""
    catalog = governed_catalog
    root, grace = catalog.bearer("root"), catalog.bearer("grace")
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    role = _status(catalog.client.post(ROLES, json={"name": "staff"}, headers=root), 201).json()
    assignees, everyone_in = f"{ROLES}/{role['id']}/assignees", f"role:{role['id']}#assignee"
    _status(catalog.client.put(assignees, json={"user": "dex~dave"}, headers=root), 200)
    catalog.store.write((catalog.person("grace"), "security_admin", "project:acme"))
    revoke = subject_tuples.revoke_naming

    async def revoke_then_the_role_is_made_an_admin(*args: Any, **kwargs: Any) -> list[fga_writes.ClientTuple]:  # noqa: ANN401 — revoke_naming's signature
        removed = await revoke(*args, **kwargs)
        await asyncio.to_thread(catalog.store.write, (everyone_in, "admin", "project:acme"))
        return removed

    monkeypatch.setattr(subject_tuples, "revoke_naming", revoke_then_the_role_is_made_an_admin)

    _status(catalog.client.delete(f"{ROLES}/{role['id']}", headers=grace), 404, NAMESPACE_NOT_FOUND)

    assert (catalog.person("dave"), "assignee", f"role:{role['id']}") in catalog.store.tuples()


def test_a_role_whose_ending_failed_part_way_is_ended_by_calling_its_door_again(governed_catalog: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401 — the conftest's GovernedCatalog
    """The role's grants go before its row, so a failure between them leaves a role with too few grants and never one with too
    many. An owner who puts erin in the role until the ownership ends leaves nobody in it."""
    catalog = governed_catalog
    root = catalog.bearer("root")
    catalog.store.write((catalog.person("root"), "admin", "estate:rask"))
    _status(catalog.client.post("/management/v1/projects", json={"id": "acme"}, headers=root), 200)
    role = _status(catalog.client.post(ROLES, json={"name": "analysts"}, headers=root), 201).json()
    _status(catalog.client.put(f"{ROLES}/{role['id']}/assignees", json={"user": "dex~dave"}, headers=root), 200)
    ending = roles.end_role

    async def fails_once(session: AsyncSession, role_id: uuid.UUID) -> bool:
        monkeypatch.setattr(roles, "end_role", ending)
        raise DatabaseUnansweredError

    delete_tuples, written = fga_writes.delete_tuples, (catalog.person("erin"), "assignee", f"role:{role['id']}")

    async def an_owner_fills_it_first(client: Any, tuples: list[fga_writes.ClientTuple], **kwargs: Any) -> list[fga_writes.ClientTuple]:  # noqa: ANN401 — delete_tuples' signature
        if any(t.relation == roles.OWNER for t in tuples):
            await asyncio.to_thread(catalog.store.write, written)
        return await delete_tuples(client, tuples, **kwargs)

    monkeypatch.setattr(roles, "end_role", fails_once)
    monkeypatch.setattr(fga_writes, "delete_tuples", an_owner_fills_it_first)
    _status(catalog.client.delete(f"{ROLES}/{role['id']}", headers=root), 503)
    assert written not in catalog.store.tuples()
    assert [listed["id"] for listed in _status(catalog.client.get(ROLES, headers=root), 200).json()["roles"]] == [role["id"]]
    assert (catalog.person("dave"), "assignee", f"role:{role['id']}") not in catalog.store.tuples()

    _status(catalog.client.delete(f"{ROLES}/{role['id']}", headers=root), 200)
    again = _status(catalog.client.post(ROLES, json={"name": "analysts"}, headers=root), 201).json()
    assert [listed["id"] for listed in _status(catalog.client.get(ROLES, headers=root), 200).json()["roles"]] == [again["id"]] != [role["id"]]
    assert not [t for t in catalog.store.tuples() if f"role:{role['id']}" in (t[0].split("#")[0], t[2])], "a tuple of the ended role survived it"
