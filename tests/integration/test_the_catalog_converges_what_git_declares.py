"""The catalog converges the projects, warehouses and service grants git declares, and the estate's own grants ([[XC-213]], [[XC-011]], ADR 0206).

The declaration is the file the chart renders from its values and the catalog mounts. A tick creates what it names and
corrects what drifted, through the functions the doors call, so an install from git holds its tenants with no call to
any door. Driven on the deployed shape: the real app with authorization on (a loopback Dex, a real OpenFGA store of the
test's own) over an S3 store, the tick run on the app's own event loop as the catalog's timer runs it.
"""

import json
import logging
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import boto3
import psycopg
import pytest
from fastapi.testclient import TestClient
from lance_namespace import ServiceUnavailableError
from psycopg import sql

from catalog.api import declaration_converge
from catalog.api.ticks import Tick
from catalog.services import warehouses
from lakehouse.database import SCHEMA
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


ESTATE_BUCKET = "estate"
CONNECTOR, IDP = "local", "dex"
#: A pipeline's service account: the kind of principal a declaration grants, never a person.
PIPELINE = "kubernetes~system:serviceaccount:default:pipeline"
#: The account git names as the declaring identity (ADR 0235), in a namespace of its own.
OPERATOR = "kubernetes~system:serviceaccount:rask-operator:rask-operator"
#: One of the release's own accounts (``LANCE_OWN_ACCOUNTS``), whose machine roles on the estate converge to git's.
MAINTENANCE = "kubernetes~system:serviceaccount:default:rask-sa-maintenance"
ROOT, ESTATE_WAREHOUSE = "estate:rask", "warehouse:lance_catalog"
WRITE, DELETE = AuditAction.ACCESS_TUPLE_WRITE, AuditAction.ACCESS_TUPLE_DELETE
PROBLEM = "application/problem+json"
#: How long a provisioning the test slows takes: three times the deadline it runs under.
_PAST_THE_DEADLINE_S = 0.3


class Estate:
    """The catalog as deployed with a declaration mounted, and what a test reads it back through."""

    def __init__(self, client: TestClient, store: Any, dex: Any, declaration: Path, database_url: str) -> None:  # noqa: ANN401 — root conftest's OpenFgaStore and DexIssuer
        self.client = client
        self.store = store
        self._dex = dex
        self._declaration = declaration
        self.database_url = database_url

    def declare(self, **declared: Any) -> None:
        """Replace the declaration, as a reconcile of the chart's ConfigMap does."""
        self._declaration.write_text(json.dumps(declared))

    def tick(self) -> declaration_converge.ConvergeTick:
        """One converge tick on the catalog app's own event loop, as its timer runs one; what the tick did."""
        app = app_of(self.client)
        assert self.client.portal is not None, "the converge ticks inside the app's lifespan"
        return self.client.portal.call(declaration_converge.tick, Tick(app, app.state.settings))

    def bearer(self, user_id: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._dex.mint(user_id, connector=CONNECTOR, audience='lance-catalog')}"}

    def record(self, warehouse_id: str) -> dict[str, Any] | None:
        """The warehouse's row as the catalog's database holds it."""
        held = seeding.read_warehouse(self.database_url, warehouse_id)
        return held.model_dump(mode="json") if held is not None else None


@contextmanager
def _catalog(moto_url: str, declaration: Path, monkeypatch: pytest.MonkeyPatch, governed: dict[str, str]) -> Generator[TestClient]:
    """The catalog over an emptied S3 store, ``declaration`` mounted (empty), under ``governed``'s auth settings."""
    s3 = boto3.resource("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    for bucket in s3.buckets.all():
        bucket.objects.all().delete()
        bucket.delete()
    s3.create_bucket(Bucket=ESTATE_BUCKET)
    declaration.write_text("{}")
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{ESTATE_BUCKET}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_DECLARATION_FILE": str(declaration),
        **governed,
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()


@pytest.fixture
def estate(  # noqa: PLR0913 — the root conftest's fixtures
    moto_url: str,
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
    dex_issuer: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> Iterator[Estate]:
    """The catalog as deployed: every caller authenticated, authorization on a real OpenFGA store of the test's own."""
    governed = {
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": json.dumps({CONNECTOR: IDP}),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
        "LANCE_OWN_ACCOUNTS": json.dumps([MAINTENANCE]),
    }
    declaration = tmp_path / "declaration.json"
    with _catalog(moto_url, declaration, monkeypatch, governed) as client:
        yield Estate(client, openfga_store, dex_issuer, declaration, catalog_database.url)


@pytest.fixture
def open_estate(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> Iterator[Estate]:
    """The catalog on a stack that authenticates nobody: no caller, no authorization store."""
    declaration = tmp_path / "declaration.json"
    with _catalog(moto_url, declaration, monkeypatch, {"RASK_OIDC_ENABLED": "false", "RASK_FGA_ENABLED": "false"}) as client:
        yield Estate(client, None, None, declaration, catalog_database.url)


def _project(project_id: str, *, admin: str = "alice") -> dict[str, Any]:
    return {"id": project_id, "admins": [f"{IDP}~{admin}"]}


def _warehouse(warehouse_id: str, project: str, **spec: Any) -> dict[str, Any]:  # noqa: ANN401 — a declaration's own fields
    return {"id": warehouse_id, "project": project, "bucket": f"{warehouse_id}-bucket", **spec}


def _grant(obj: str, relation: str) -> dict[str, str]:
    return {"object": obj, "relation": relation, "principal": PIPELINE}


def test_a_tick_makes_every_declared_project_warehouse_and_service_grant_with_no_door_called(estate: Estate) -> None:
    estate.declare(
        projects=[_project("acme"), _project("research", admin="bob")],
        warehouses=[_warehouse("acme", "acme"), _warehouse("lab", "research")],
        grants=[_grant("warehouse:acme", "writer")],
    )

    estate.tick()

    alice, bob = estate.bearer("alice"), estate.bearer("bob")
    projects = {project: estate.client.get(f"/management/v1/projects/{project}", headers=who).json() for project, who in (("acme", alice), ("research", bob))}
    listed = {who: sorted(estate.client.get("/v1/namespace/$/list", headers=headers).json()["namespaces"]) for who, headers in (("alice", alice), ("bob", bob))}
    assert {project: (answer["project"], answer["managed_by"]) for project, answer in projects.items()} == {
        "acme": ("acme", "git"),
        "research": ("research", "git"),
    }
    assert listed == {"alice": ["acme"], "bob": ["lab"]}
    assert (fga_ids.user_object(PIPELINE), "writer", "warehouse:acme") in estate.store.tuples()


def _declared_acme(estate: Estate) -> None:
    """An estate whose declaration names project ``acme`` and its warehouse ``acme``, converged."""
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")])
    estate.tick()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        pytest.param("POST", "/management/v1/warehouses/acme/deactivate", None, id="warehouse-status"),
        pytest.param("POST", "/management/v1/warehouses/acme/protection", {"protected": True}, id="warehouse-protection"),
        pytest.param("POST", "/management/v1/warehouses", {"id": "acme", "project": "acme", "bucket": "acme-bucket"}, id="warehouse-re-post"),
        pytest.param("DELETE", "/management/v1/warehouses/acme", None, id="warehouse-delete"),
        pytest.param("POST", "/management/v1/projects/acme/protection", {"protected": True}, id="project-protection"),
        pytest.param("DELETE", "/management/v1/projects/acme", None, id="project-delete"),
    ],
)
def test_a_door_refuses_to_change_what_git_declares(
    estate: Estate, caplog: pytest.LogCaptureFixture, method: str, path: str, body: dict[str, Any] | None
) -> None:
    """Each door that changes what a declaration owns, asked by the project's own admin, who could otherwise make the change."""
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    _declared_acme(estate)
    before = (estate.record("acme"), estate.client.get("/management/v1/projects/acme", headers=estate.bearer("alice")).json())

    refused = estate.client.request(method, path, json=body, headers=estate.bearer("alice"))

    assert (refused.status_code, refused.headers["content-type"], refused.json()["code"]) == (403, PROBLEM, 15), refused.text
    assert "declared in git" in refused.json()["detail"]
    assert (estate.record("acme"), estate.client.get("/management/v1/projects/acme", headers=estate.bearer("alice")).json()) == before
    denied = [r.__dict__ for r in caplog.records if r.name == AUDIT_LOGGER and r.__dict__.get("audit.reason") == "managed_by_git"]
    assert [(d["audit.outcome"], d["audit.subject"], d["audit.resource"].partition(":")[2]) for d in denied] == [(AuditOutcome.DENY, f"{IDP}~alice", "acme")]


def test_a_stack_that_authenticates_nobody_still_refuses_a_re_post_of_a_declared_warehouse(open_estate: Estate) -> None:
    _declared_acme(open_estate)
    before = open_estate.record("acme")

    refused = open_estate.client.post("/management/v1/warehouses", json={"id": "acme", "project": "acme", "bucket": "acme-bucket", "protected": True})

    assert (refused.status_code, refused.json()["code"], open_estate.record("acme")) == (403, 15, before), refused.text


def test_a_warehouse_whose_establish_failed_is_completed_by_the_next_tick_and_then_left_alone(estate: Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure is the warehouse's row in its own catalog, written after its record: a tick that took the record
    for the whole warehouse would leave it without a row for good, and locked against the re-POST that mends it."""
    row, attempts = warehouses.ensure_catalog_row, []

    def failing_once(ns: Any, warehouse_id: str) -> None:  # noqa: ANN401 — the namespace connection the door hands it
        attempts.append(warehouse_id)
        if attempts.count("acme") == 1:
            raise OSError("the store did not answer")
        row(ns, warehouse_id)

    monkeypatch.setattr(warehouses, "ensure_catalog_row", failing_once)
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")])

    ticks = [estate.tick() for _ in range(3)]

    made = estate.client.post("/v1/namespace/acme$sales/create", json={}, headers=estate.bearer("alice"))
    assert [(tick.converged, tick.failed) for tick in ticks] == [(["project:acme"], ["warehouse:acme"]), (["warehouse:acme"], []), ([], [])]
    assert (made.status_code, (estate.record("acme") or {}).get("managed_by")) == (200, "git"), made.text


def test_a_declared_warehouse_whose_create_outlives_the_request_deadline_writes_no_row(estate: Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The converge's create is held to a door's deadline: its row's commit is refused once the deadline has passed since
    the create began, so a bucket older than the deadline is claimed by a committed row or by none, which the drift report
    relies on to judge every bucket older than the deadline."""
    provision = warehouses.provision_bucket

    def provisioned_past_the_deadline(bucket: str, storage_options: StorageOptions) -> None:
        time.sleep(_PAST_THE_DEADLINE_S)
        provision(bucket, storage_options)

    monkeypatch.setattr(warehouses, "provision_bucket", provisioned_past_the_deadline)
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")])
    app = app_of(estate.client)
    assert estate.client.portal is not None, "the converge ticks inside the app's lifespan"
    hurried = app.state.settings.model_copy(update={"request_deadline_seconds": _PAST_THE_DEADLINE_S / 3})

    tick = estate.client.portal.call(declaration_converge.tick, Tick(app, hurried))

    assert (tick.failed, estate.record("acme")) == (["warehouse:acme"], None)


def test_a_warehouse_git_declares_in_another_project_than_it_stands_in_is_left_as_it_is(estate: Estate) -> None:
    projects = [_project("acme"), _project("research", admin="bob")]
    estate.declare(projects=projects, warehouses=[_warehouse("shared", "acme")])
    estate.tick()
    before = estate.record("shared")
    estate.declare(projects=projects, warehouses=[_warehouse("shared", "research", active=False, protected=True)])

    answer = estate.tick()

    assert (answer.converged, answer.failed, estate.record("shared")) == ([], ["warehouse:shared"], before)


def test_a_paged_root_listing_shows_every_warehouse_the_caller_sees(estate: Estate) -> None:
    """Warehouses sort before the estate's own id and one after it, and two of them sort one way by code point and the
    other by the database's collation (`a-ac` and `aab`): the cursor walks them all in one order, a page at a time."""
    warehouses = [_warehouse(name, "acme") for name in ("aab", "a-ac", "aad", "zzz")]
    estate.declare(projects=[_project("acme")], warehouses=warehouses)
    estate.tick()
    estate.store.write((fga_ids.user_object(f"{IDP}~alice"), "reader", "warehouse:lance_catalog"))
    alice, seen, token = estate.bearer("alice"), [], ""

    while token is not None:
        page = estate.client.get("/v1/namespace/$/list", params={"limit": 1, **({"page_token": token} if token else {})}, headers=alice).json()
        seen += page["namespaces"]
        token = page.get("page_token")

    assert seen == ["a-ac", "aab", "aad", "lance_catalog", "zzz"]


def test_a_deactivated_warehouse_is_told_only_to_a_caller_its_door_would_admit(estate: Estate) -> None:
    """Bob holds nothing on the warehouse: he is answered for a namespace that stands in it as for a name in no
    warehouse at all. Alice administers it, and is told at a door that opens the namespace and at one that does not."""
    _declared_acme(estate)
    assert estate.client.post("/v1/namespace/acme$sales/create", json={}, headers=estate.bearer("alice")).status_code == 200
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme", active=False)])
    estate.tick()
    describe, managed_access = "/v1/namespace/{name}/describe", "/management/v1/namespace/{name}/managed-access/describe"

    def answered(who: str, name: str, door: str) -> tuple[int, int, str]:
        answer = estate.client.post(door.format(name=name), json={}, headers=estate.bearer(who)).json()
        return answer["status"], answer["code"], answer["detail"].replace(name, "<name>")

    told = {door: answered("alice", "acme$sales", door) for door in (describe, managed_access)}
    assert answered("bob", "acme$sales", describe) == answered("bob", "nowhere$sales", describe)
    assert {door: (status, code, "deactivated" in detail) for door, (status, code, detail) in told.items()} == {
        describe: (403, 15, True),
        managed_access: (403, 15, True),
    }


def _declared_writes(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str, str]]:
    """Each tuple the declaration wrote or deleted, as the audit trail names it: action, grantee, relation, object."""
    rows = [r.__dict__ for r in caplog.records if r.name == AUDIT_LOGGER and r.__dict__.get("audit.subject") == "system:declaration"]
    return sorted(
        (row["audit.action"], row["audit.grantee"], row["audit.relation"], row["audit.resource"]) for row in rows if row["audit.action"] in (WRITE, DELETE)
    )


def test_a_fresh_install_grants_the_estate_admin_git_declares_and_audits_each_tuple(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(estate={"admins": [f"{IDP}~alice"]})

    estate.tick()

    alice = fga_ids.user_object(f"{IDP}~alice")
    assert _declared_writes(caplog) == [(WRITE, alice, "admin", ROOT), (WRITE, alice, "owner", ESTATE_WAREHOUSE)]
    assert {(alice, "admin", ROOT), (alice, "owner", ESTATE_WAREHOUSE)} <= estate.store.tuples()


def test_a_tick_on_an_estate_as_declared_changes_nothing(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(
        projects=[_project("acme")],
        warehouses=[_warehouse("acme", "acme")],
        estate={"admins": [f"{IDP}~alice"], "roles": [{"relation": "reclaimer", "principal": MAINTENANCE}]},
    )
    estate.tick()
    held = estate.store.tuples()
    caplog.clear()

    answer = estate.tick()

    assert (answer.converged, answer.grants_written, answer.grants_revoked, answer.failed) == ([], 0, 0, [])
    assert (_declared_writes(caplog), estate.store.tuples()) == ([], held)


def test_another_estate_admin_in_git_moves_both_grants_and_the_audit_trail_names_each(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(estate={"admins": [f"{IDP}~alice"]})
    estate.tick()
    caplog.clear()
    estate.declare(estate={"admins": [f"{IDP}~carol"]})

    estate.tick()

    alice, carol = fga_ids.user_object(f"{IDP}~alice"), fga_ids.user_object(f"{IDP}~carol")
    assert _declared_writes(caplog) == [
        (DELETE, alice, "admin", ROOT),
        (DELETE, alice, "owner", ESTATE_WAREHOUSE),
        (WRITE, carol, "admin", ROOT),
        (WRITE, carol, "owner", ESTATE_WAREHOUSE),
    ]
    assert {(user, relation, obj) for user, relation, obj in estate.store.tuples() if obj in (ROOT, ESTATE_WAREHOUSE) and relation in ("admin", "owner")} == {
        (carol, "admin", ROOT),
        (carol, "owner", ESTATE_WAREHOUSE),
    }


def test_an_estate_admin_whose_successor_could_not_be_granted_keeps_the_estate(estate: Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """The store refuses carol's grant on the tick that moves the estate to her: alice keeps both rungs until carol
    holds them, so the estate never stands without an administrator between ticks."""
    estate.declare(estate={"admins": [f"{IDP}~alice"]})
    estate.tick()
    alice, carol = fga_ids.user_object(f"{IDP}~alice"), fga_ids.user_object(f"{IDP}~carol")
    write = fga_writes.write_tuples

    async def refusing_carol(client: Any, tuples: list[fga_writes.ClientTuple], **kwargs: Any) -> Any:
        if any(t.user == carol for t in tuples):
            raise ServiceUnavailableError("the store did not answer")
        return await write(client, tuples, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", refusing_carol)
    estate.declare(estate={"admins": [f"{IDP}~carol"]})

    answer = estate.tick()

    held = {(user, relation, obj) for user, relation, obj in estate.store.tuples() if obj in (ROOT, ESTATE_WAREHOUSE) and relation in ("admin", "owner")}
    assert (answer.grants_revoked, held) == (0, {(alice, "admin", ROOT), (alice, "owner", ESTATE_WAREHOUSE)})


def test_a_machine_role_git_stopped_declaring_is_taken_from_the_release_and_one_granted_elsewhere_stands(estate: Estate) -> None:
    """The release's own account held ``reconciler`` before any ledger did, as an earlier install writes it; a pipeline
    outside the release was made a ``decider`` at a door. Git declares neither, so only the release's role goes."""
    maintenance, pipeline = fga_ids.user_object(MAINTENANCE), fga_ids.user_object(PIPELINE)
    estate.store.write((maintenance, "reconciler", ROOT), (maintenance, "reclaimer", ROOT), (pipeline, "decider", ROOT))
    estate.declare(estate={"roles": [{"relation": "reclaimer", "principal": MAINTENANCE}]})

    estate.tick()

    held = {(user, relation) for user, relation, obj in estate.store.tuples() if obj == ROOT}
    assert held == {(maintenance, "reclaimer"), (pipeline, "decider")}


@pytest.mark.parametrize(
    "granted",
    [
        pytest.param({"grants": [{"object": "warehouse:../acme", "relation": "writer", "principal": PIPELINE}]}, id="object-id-no-control-id"),
        pytest.param({"grants": [{"object": "warehouse:acme", "relation": "writer", "principal": f"{IDP}~alice"}]}, id="a-person"),
        pytest.param({"estate": {"admins": [PIPELINE]}}, id="a-machine-administers-the-estate"),
        pytest.param({"estate": {"roles": [{"relation": "reclaimer", "principal": f"{IDP}~alice"}]}}, id="a-person-holds-a-machine-role"),
        pytest.param({"estate": {"roles": [{"relation": "admin", "principal": MAINTENANCE}]}}, id="a-role-that-is-no-machine-role"),
    ],
)
def test_a_declaration_granting_what_it_may_not_converges_nothing(estate: Estate, granted: dict[str, Any]) -> None:
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")], **granted)

    answer = estate.tick()

    assert (answer.converged, answer.failed, estate.record("acme")) == ([], ["declaration"], None)


def test_a_tick_corrects_a_declared_warehouse_that_drifted(estate: Estate) -> None:
    """The drift is planted on the row itself, as nothing but a write past the doors can make it."""
    _declared_acme(estate)
    with psycopg.connect(estate.database_url, autocommit=True) as owner:
        owner.execute(sql.SQL("UPDATE {} SET status = 'deactivated' WHERE id = 'acme'").format(sql.Identifier(SCHEMA, "warehouses")))

    answer = estate.tick()

    assert (answer.converged, (estate.record("acme") or {}).get("status")) == (["warehouse:acme"], "active")


def test_a_grant_removed_from_git_is_revoked_and_one_made_at_a_door_stands(estate: Estate) -> None:
    """The catalog revokes only a tuple it wrote from the declaration: the reader grant here was made at the warehouse's
    access door before git ever declared it, so removing it from git takes nothing."""
    _declared_acme(estate)
    at_the_door = estate.client.post(
        "/management/v1/warehouse/acme/access/grant", json={"user": PIPELINE, "relation": "reader"}, headers=estate.bearer("alice")
    )
    assert at_the_door.status_code == 200, at_the_door.text
    estate.declare(
        projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")], grants=[_grant("warehouse:acme", "reader"), _grant("warehouse:acme", "writer")]
    )
    estate.tick()
    estate.declare(projects=[_project("acme")], warehouses=[_warehouse("acme", "acme")])

    estate.tick()

    held = {relation for user, relation, obj in estate.store.tuples() if user == fga_ids.user_object(PIPELINE) and obj == "warehouse:acme"}
    assert held == {"reader"}


def _released_acme(estate: Estate) -> dict[str, str]:
    """An estate whose project ``acme`` and warehouse ``acme`` were declared, hold a table, and are declared no more; alice's headers."""
    alice = estate.bearer("alice")
    _declared_acme(estate)
    assert estate.client.post("/v1/namespace/acme$sales/create", json={}, headers=alice).status_code == 200
    assert estate.client.post("/v1/table/acme$sales$t/declare", json={}, headers=alice).status_code == 200
    estate.declare()
    return alice


def test_a_project_removed_from_git_is_released_and_keeps_its_data(estate: Estate) -> None:
    alice = _released_acme(estate)

    answer = estate.tick()

    project = estate.client.get("/management/v1/projects/acme", headers=alice).json()
    assert (sorted(answer.released), answer.grants_revoked, answer.failed) == (["project:acme", "warehouse:acme"], 0, [])
    assert (fga_ids.user_object(f"{IDP}~alice"), "admin", "project:acme") in estate.store.tuples()
    assert (project["managed_by"], (estate.record("acme") or {}).get("managed_by")) == ("self", None)
    assert estate.client.get("/v1/namespace/acme$sales/table/list", headers=alice).json()["tables"] == ["t"]


def test_a_tick_releases_nothing_where_git_names_a_declaring_identity(estate: Estate) -> None:
    """The declaring identity marks what this declaration never lists (ADR 0235), so a tick that released every mark
    the declaration does not name would unlock each of those."""
    _declared_acme(estate)
    estate.declare(estate={"roles": [{"relation": "operator", "principal": OPERATOR}]})

    answer = estate.tick()

    project = estate.client.get("/management/v1/projects/acme", headers=estate.bearer("alice")).json()
    assert (answer.released, answer.failed) == ([], [])
    assert (project["managed_by"], (estate.record("acme") or {}).get("managed_by")) == ("git", "git")


def test_a_role_the_declaring_identity_made_is_released_once_git_names_no_declaring_identity(estate: Estate) -> None:
    """A declared role is the declaring identity's alone, so once git names none the tick hands it to its project's
    role doors, where the project's admin fills it again."""
    acme = {"projects": [_project("acme")], "warehouses": [_warehouse("acme", "acme")]}
    estate.declare(**acme, estate={"roles": [{"relation": "operator", "principal": OPERATOR}]})
    estate.tick()
    estate.store.write((fga_ids.user_object(f"{IDP}~reconciler"), "operator", ROOT))
    operator = estate.bearer("reconciler")
    roles = "/management/v1/projects/acme/roles"
    made = estate.client.post(roles, json={"name": "analysts", "managed_by": "git"}, headers=operator)
    estate.declare(**acme)

    answer = estate.tick()

    alice = estate.bearer("alice")
    role = made.json()["id"]
    filled = estate.client.put(f"{roles}/{role}/assignees", json={"user": f"{IDP}~bob"}, headers=alice)
    assert (made.status_code, answer.released, answer.failed) == (201, [f"role:{role}"], [])
    assert (filled.status_code, filled.json()["managed_by"]) == (200, "self")


def test_a_released_warehouse_is_changed_at_its_doors_again(estate: Estate) -> None:
    alice = _released_acme(estate)
    estate.tick()

    deactivated = estate.client.post("/management/v1/warehouses/acme/deactivate", headers=alice)

    assert (deactivated.status_code, deactivated.json().get("status")) == (200, "deactivated"), deactivated.text


def test_the_declaring_identitys_revoke_takes_back_only_a_rung_it_granted_and_a_tick_takes_none_of_them(estate: Estate) -> None:
    """A rung the declaring identity grants where the store lacked it is recorded as its own, which the catalog's tick
    reads as none of its: the tick revokes nothing of it. A rung somebody granted at the door first is theirs, so the
    identity's grant of it records nothing and its revoke leaves it, at a warehouse's door, a namespace's and a
    project's members alike. Its records of a project and a warehouse end with them: a rung granted at a door on one
    made again under the id is not the identity's to take back, and neither is a rung somebody took away and granted
    again at the door, on the members door and a namespace's. Each writer keeps its own record of one tuple: a record
    of the identity's whose rung was removed at the raw tuple door does not stand in for the tick's record of that rung, which the tick writes and later takes back."""
    acme = {
        "projects": [_project("acme")],
        "warehouses": [_warehouse("acme", "acme")],
        "estate": {"roles": [{"relation": "operator", "principal": OPERATOR}]},
    }
    estate.declare(**acme)
    estate.tick()
    identity = (fga_ids.user_object(f"{IDP}~reconciler"), "operator", ROOT)
    estate.store.write(identity, (fga_ids.user_object(f"{IDP}~alice"), "admin", ROOT))
    operator, alice = estate.bearer("reconciler"), estate.bearer("alice")
    beta = [("/management/v1/projects", {"id": "beta"}), ("/management/v1/warehouses", {"id": "beta", "project": "beta", "bucket": "beta-bucket"})]
    made = [estate.client.post(door, json=body, headers=alice) for door, body in (*beta, ("/v1/namespace/acme$sales/create", {}))]
    doors = {name: f"/management/v1/{name}/access" for name in ("warehouse/acme", "namespace/acme$sales", "warehouse/beta", "projects/beta")}
    reader, writer, decider = ({"user": PIPELINE, "relation": relation} for relation in ("reader", "writer", "decider"))
    theirs = [("warehouse/acme", reader), ("namespace/acme$sales", reader)]
    gits = [("warehouse/acme", writer), ("namespace/acme$sales", writer), ("warehouse/beta", reader), ("projects/beta", decider)]
    members, bob, carol = "/management/v1/projects/acme/members", {"user": f"{IDP}~bob", "relation": "member"}, {"user": f"{IDP}~carol", "relation": "member"}
    at_a_door = [estate.client.post(f"{doors[name]}/grant", json=rung, headers=alice) for name, rung in theirs]
    at_a_door.append(estate.client.put(members, json=bob, headers=alice))
    declared = [estate.client.post(f"{doors[name]}/grant", json=rung, headers=operator) for name, rung in (*theirs, *gits)]
    declared += [estate.client.put(members, json=person, headers=operator) for person in (bob, carol)]
    remade = [
        estate.client.delete("/management/v1/warehouses/beta", params={"purge_bucket": "true"}, headers=alice),
        estate.client.delete("/management/v1/projects/beta", headers=alice),
        *(estate.client.post(door, json=body, headers=alice) for door, body in beta),
        *(estate.client.post(f"{doors[name]}/grant", json=rung, headers=alice) for name, rung in gits[2:]),
    ]

    ticked = estate.tick()
    after_the_tick = _pipeline_holds(estate)
    revoked = [estate.client.post(f"{doors[name]}/revoke", json=rung, headers=operator) for name, rung in (*theirs, *gits)]
    revoked += [estate.client.request("DELETE", members, json=person, headers=operator) for person in (bob, carol)]
    dave = {"user": f"{IDP}~dave", "relation": "member"}
    regranted = [
        estate.client.put(members, json=dave, headers=operator),
        estate.client.request("DELETE", members, json=dave, headers=alice),
        estate.client.put(members, json=dave, headers=alice),
        estate.client.request("DELETE", members, json=dave, headers=operator),
        estate.client.post(f"{doors['namespace/acme$sales']}/grant", json=writer, headers=operator),
        estate.client.post(f"{doors['namespace/acme$sales']}/revoke", json=writer, headers=alice),
        estate.client.post(f"{doors['namespace/acme$sales']}/grant", json=writer, headers=alice),
        estate.client.post(f"{doors['namespace/acme$sales']}/revoke", json=writer, headers=operator),
    ]

    after_the_revokes = _pipeline_holds(estate)
    raw = {"user": fga_ids.user_object(PIPELINE), "relation": "writer", "object": "warehouse:acme"}
    regranted += [
        estate.client.post(f"{doors['warehouse/acme']}/grant", json=writer, headers=operator),
        estate.client.request("DELETE", "/management/v1/access/tuples", json=raw, headers=alice),
    ]
    estate.declare(**acme, grants=[_grant("warehouse:acme", "writer")])
    written = estate.tick()
    estate.declare(**acme)
    taken_back = estate.tick()

    sales = f"namespace:{estate.client.post('/v1/namespace/acme$sales/describe', json={}, headers=alice).json()['properties']['rask.uuid']}"
    kept = {("reader", "warehouse:acme"), ("reader", sales), ("reader", "warehouse:beta"), ("decider", "project:beta")}
    answers = (*made, *at_a_door, *declared, *remade, *revoked, *regranted)
    assert [answer.status_code for answer in answers] == [200] * len(answers), [
        (answer.request.url.path, answer.text) for answer in answers if answer.status_code != 200
    ]
    assert (ticked.grants_revoked, ticked.failed) == (0, [])
    assert after_the_tick == kept | {("writer", "warehouse:acme"), ("writer", sales)}
    regranted_at_a_door = kept | {("writer", sales)}
    assert (after_the_revokes, _pipeline_holds(estate)) == (regranted_at_a_door, regranted_at_a_door)
    assert (written.grants_written, taken_back.grants_revoked, taken_back.failed) == (1, 1, [])
    members_of_acme = {user for user, relation, obj in estate.store.tuples() if (relation, obj) == ("member", "project:acme")}
    assert members_of_acme == {fga_ids.user_object(f"{IDP}~{person}") for person in ("bob", "dave")}


def _pipeline_holds(estate: Estate) -> set[tuple[str, str]]:
    return {(relation, obj) for user, relation, obj in estate.store.tuples() if user == fga_ids.user_object(PIPELINE)}
