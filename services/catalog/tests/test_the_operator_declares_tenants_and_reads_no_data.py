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

from catalog.services import warehouses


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


def test_the_operator_makes_a_project_git_declares_and_sets_its_protection(estate: Any) -> None:  # noqa: ANN401
    """The estate's administrator, who makes projects at this door, is refused a create of the one git declares, and
    is granted nothing on it."""
    made = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    armed = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(OPERATOR))
    made_again = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(ROOT))

    assert _refusal(made_again) == GIT_OWNS_IT
    assert (made.status_code, made.json()) == (200, {"project": PROJECT, "warehouses": [], "admins": [], "protected": False, "managed_by": "git"})
    assert (armed.status_code, armed.json()) == (200, {"id": PROJECT, "protected": True})
    assert _project(estate, OPERATOR) == {
        "project": PROJECT,
        "warehouses": [],
        "admins": [],
        "protected": True,
        "protected_by": estate.person(OPERATOR),
        "managed_by": "git",
    }


def test_a_project_is_marked_only_by_adopting_it_and_released_only_by_its_release(estate: Any, catalog_database: Any) -> None:  # noqa: ANN401
    """A project that stands is not the operator's to change by a create: a plain create is refused, a declared one
    answers that git does not declare it, and each leaves it as it stood and files nothing to announce."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    stood = _project(estate, ROOT)

    plain = estate.client.post("/management/v1/projects", json={"id": PROJECT}, headers=estate.bearer(OPERATOR))
    declared = estate.client.post("/management/v1/projects", json={"id": PROJECT, "managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))
    filed = filed_doors(catalog_database.url, f"project:{PROJECT}")
    after_creates = _project(estate, ROOT)
    adopted = estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})
    released = estate.ok(f"/management/v1/projects/{PROJECT}/release", OPERATOR, json={})

    assert (plain.status_code, plain.json()["code"]) == (403, 15)
    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert read.status_code == 404, "the operator reads only what git declares"
    assert filed == []
    as_made = {"project": PROJECT, "warehouses": [], "admins": [f"dex~{ROOT}"], "protected": False, "managed_by": "self"}
    assert after_creates == stood == as_made | {"protected_by": None}
    assert adopted == as_made | {"managed_by": "git"}
    assert released == as_made


def test_a_project_git_declares_refuses_every_caller_but_the_operator(estate: Any) -> None:  # noqa: ANN401
    """alice administers the estate and the project, and is refused its protection, its delete and its release; the
    operator's delete retires it, and takes no force."""
    estate.ok("/management/v1/projects", ROOT, json={"id": PROJECT})
    estate.ok("/management/v1/projects", OPERATOR, json={"id": PROJECT, "managed_by": "git", "adopt": True})

    protection = estate.client.post(f"/management/v1/projects/{PROJECT}/protection", json={"protected": True}, headers=estate.bearer(ROOT))
    delete = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(ROOT))
    release = estate.client.post(f"/management/v1/projects/{PROJECT}/release", json={}, headers=estate.bearer(ROOT))
    stands = _project(estate, ROOT)
    forced = estate.client.delete(f"/management/v1/projects/{PROJECT}", params={"force": "true"}, headers=estate.bearer(OPERATOR))
    retired = estate.client.delete(f"/management/v1/projects/{PROJECT}", headers=estate.bearer(OPERATOR))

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
    that git does not declare it and leaves it as it stood."""
    stood = estate.ok("/management/v1/warehouses", ROOT, json=tenant)

    declared = estate.client.post("/management/v1/warehouses", json=tenant | {"managed_by": "git"}, headers=estate.bearer(OPERATOR))
    read = estate.client.get(f"/management/v1/warehouses/{WAREHOUSE}", headers=estate.bearer(OPERATOR))
    after_create = _warehouse(estate)
    adopted = estate.ok("/management/v1/warehouses", OPERATOR, json=tenant | {"managed_by": "git", "adopt": True})
    plain = estate.client.post("/management/v1/warehouses", json=tenant, headers=estate.bearer(ROOT))
    released = estate.ok(f"/management/v1/warehouses/{WAREHOUSE}/release", OPERATOR, json={})

    assert (declared.status_code, declared.json()["code"], declared.json()["type"]) == (409, 2, NOT_GITS)
    assert (read.status_code, read.json()["code"]) == (403, 15), "the operator reads only what git declares"
    assert after_create == stood
    assert adopted == stood | {"managed_by": "git"}
    assert _refusal(plain) == _warehouse_is_gits()
    assert released == stood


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
