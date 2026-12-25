"""The catalog grants the administrators and service roles the chart declares, and revokes those it stops declaring.

The chart writes them to a file, and a timer of the catalog compares that file with the grants. The operator's own
identity may be declared there too. It marks what it makes as `managed_by: git`, and then only it may change those.
"""

import copy
import json
import logging
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import boto3
import httpx
import pytest
from fastapi.testclient import TestClient
from lance_namespace import ServiceUnavailableError

from catalog.api import declaration_converge, name_steps
from catalog.api.ticks import Tick
from catalog.services import commit_authors, committed_files
from lakehouse.governed import fga_ids, fga_writes
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction
from lakehouse.governed.auth import tuple_migrations
from lakehouse.governed.auth.write_model import model_document
from tests import seeding
from tests.app_state import app_of
from tests.exported_points import Exported
from tests.governed_catalog import CATALOG_ACCOUNT
from tests.postgres_server import PostgresDatabase


ESTATE_BUCKET = "estate"
CONNECTOR, IDP = "local", "dex"
#: The service account of somebody's pipeline.
PIPELINE = "kubernetes~system:serviceaccount:default:pipeline"
#: The operator's account, called the declaring identity here.
OPERATOR_ACCOUNT = "rask-operator"
OPERATOR = f"kubernetes~system:serviceaccount:{OPERATOR_ACCOUNT}:{OPERATOR_ACCOUNT}"
SA_AUDIENCE = "rask-catalog"
#: One of the release's own accounts (`LANCE_OWN_ACCOUNTS`). It holds only the roles the chart declares for it.
MAINTENANCE = "kubernetes~system:serviceaccount:default:rask-sa-maintenance"
ROOT, ESTATE_WAREHOUSE = "estate:rask", "warehouse:lance_catalog"
WRITE, DELETE = AuditAction.ACCESS_TUPLE_WRITE, AuditAction.ACCESS_TUPLE_DELETE


class Estate:
    """A running catalog, the declaration it reads, and its OpenFGA store and database."""

    def __init__(self, client: TestClient, store: Any, dex: Any, declaration: Path, database_url: str, sa: Any = None) -> None:  # noqa: ANN401, PLR0913 — root conftest's OpenFgaStore, DexIssuer and ServiceAccountIssuer
        self.client = client
        self.store = store
        self._dex = dex
        self._sa = sa
        self._declaration = declaration
        self.database_url = database_url

    def declare(self, **declared: Any) -> None:
        """Replace the declaration. Nothing changes until the next `tick`."""
        self._declaration.write_text(json.dumps(declared))

    def tick(self) -> declaration_converge.ConvergeTick:
        """Do what the catalog's timer does once, on the app's own event loop."""
        app = app_of(self.client)
        assert self.client.portal is not None, "the converge ticks inside the app's lifespan"
        return self.client.portal.call(declaration_converge.tick, Tick(app, app.state.settings))

    def bearer(self, user_id: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._dex.mint(user_id, connector=CONNECTOR, audience='lance-catalog')}"}

    def declaring_identity(self) -> dict[str, str]:
        """The headers `OPERATOR` signs in with."""
        return {"Authorization": f"Bearer {self._sa.mint(OPERATOR_ACCOUNT, audience=SA_AUDIENCE, namespace=OPERATOR_ACCOUNT)}"}

    def record(self, warehouse_id: str) -> dict[str, Any] | None:
        """The warehouse's row in the catalog's database, or `None`."""
        held = seeding.read_warehouse(self.database_url, warehouse_id)
        return held.model_dump(mode="json") if held is not None else None


@contextmanager
def _catalog(moto_url: str, declaration: Path, monkeypatch: pytest.MonkeyPatch, governed: dict[str, str]) -> Generator[TestClient]:
    """The catalog with an empty declaration and `governed` as its sign-in settings. Empties the moto store first."""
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
    sa_issuer: Any,  # noqa: ANN401 — the root conftest's ServiceAccountIssuer
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_database: PostgresDatabase,
) -> Iterator[Estate]:
    """A catalog where every caller signs in and OpenFGA decides, on a store of the test's own."""
    governed = {
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": "dex",
        "RASK_OIDC_CONNECTORS": json.dumps({CONNECTOR: IDP}),
        "RASK_SA_ISSUER": sa_issuer.issuer,
        "RASK_SA_AUDIENCE": SA_AUDIENCE,
        "RASK_SA_FETCH_TOKEN_FILE": str(sa_issuer.fetch_token_file),
        "RASK_SA_CA_FILE": str(sa_issuer.ca_file),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
        "LANCE_OWN_ACCOUNTS": json.dumps([MAINTENANCE, CATALOG_ACCOUNT]),
    }
    declaration = tmp_path / "declaration.json"
    with _catalog(moto_url, declaration, monkeypatch, governed) as client:
        yield Estate(client, openfga_store, dex_issuer, declaration, catalog_database.url, sa_issuer)


@pytest.fixture
def open_estate(moto_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, catalog_database: PostgresDatabase) -> Iterator[Estate]:
    """A catalog without sign-in and without OpenFGA."""
    declaration = tmp_path / "declaration.json"
    with _catalog(moto_url, declaration, monkeypatch, {"RASK_OIDC_ENABLED": "false", "RASK_FGA_ENABLED": "false"}) as client:
        yield Estate(client, None, None, declaration, catalog_database.url)


def _made_acme(estate: Estate, *warehouses: str) -> dict[str, str]:
    """Alice, an administrator of the estate, makes project `acme` and `warehouses` in it. Returns her headers."""
    estate.store.write((fga_ids.user_object(f"{IDP}~alice"), "admin", ROOT))
    alice = estate.bearer("alice")
    made = [estate.client.post("/management/v1/projects", json={"id": "acme"}, headers=alice)]
    made += [
        estate.client.post("/management/v1/warehouses", json={"id": w, "project": "acme", "bucket": f"{w}-bucket"}, headers=alice)
        for w in warehouses or ("acme",)
    ]
    assert [answer.status_code for answer in made] == [200] * len(made), [answer.text for answer in made]
    return alice


def test_a_paged_root_listing_shows_every_warehouse_the_caller_sees(estate: Estate) -> None:
    """`a-ac` and `aab` sort one way in Python and the other way in the database.

    The pages must keep to one order, or a warehouse is left out or shown twice.
    """
    alice, seen, token = _made_acme(estate, "aab", "a-ac", "aad", "zzz"), [], ""
    estate.store.write((fga_ids.user_object(f"{IDP}~alice"), "reader", ESTATE_WAREHOUSE))

    while token is not None:
        page = estate.client.get("/v1/namespace/$/list", params={"limit": 1, **({"page_token": token} if token else {})}, headers=alice).json()
        seen += page["namespaces"]
        token = page.get("page_token")

    assert seen == ["a-ac", "aab", "aad", "lance_catalog", "zzz"]


def test_a_deactivated_warehouse_is_told_only_to_a_caller_its_door_would_admit(estate: Estate) -> None:
    """Bob holds nothing on the warehouse, so he gets the same answer as for a warehouse that does not exist.

    Alice administers it and is told that it is deactivated. She can still revoke Carol's grants in it, and grant nothing.
    """
    alice = _made_acme(estate)
    assert estate.client.post("/v1/namespace/acme$sales/create", json={}, headers=alice).status_code == 200
    assert estate.client.post("/v1/table/acme$sales$orders/declare", json={}, headers=alice).status_code == 200
    carol, held = {"user": f"{IDP}~carol", "relation": "reader"}, ("namespace/acme$sales", "table/acme$sales$orders")
    for on in held:
        assert estate.client.post(f"/management/v1/{on}/access/grant", json=carol, headers=alice).status_code == 200
    assert estate.client.post("/management/v1/warehouses/acme/deactivate", headers=alice).status_code == 200
    describe, managed_access = "/v1/namespace/{name}/describe", "/management/v1/namespace/{name}/managed-access/describe"

    def access(who: str, change: str) -> list[int]:
        return [estate.client.post(f"/management/v1/{on}/access/{change}", json=carol, headers=estate.bearer(who)).status_code for on in held]

    def answered(who: str, name: str, door: str) -> tuple[int, int, str]:
        answer = estate.client.post(door.format(name=name), json={}, headers=estate.bearer(who)).json()
        return answer["status"], answer["code"], answer["detail"].replace(name, "<name>")

    told = {door: answered("alice", "acme$sales", door) for door in (describe, managed_access)}
    assert answered("bob", "acme$sales", describe) == answered("bob", "nowhere$sales", describe)
    assert {door: (status, code, "deactivated" in detail) for door, (status, code, detail) in told.items()} == {
        describe: (403, 15, True),
        managed_access: (403, 15, True),
    }
    assert (access("bob", "revoke"), access("alice", "revoke"), access("alice", "grant")) == ([403, 403], [200, 200], [403, 403])
    assert [t for t in estate.store.tuples() if t[0] == fga_ids.user_object(f"{IDP}~carol")] == []


def _declared_writes(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str, str, str]]:
    """What the audit log says the declaration granted and revoked: action, grantee, relation and object."""
    rows = [r.__dict__ for r in caplog.records if r.name == AUDIT_LOGGER and r.__dict__.get("audit.subject") == "system:declaration"]
    return sorted(
        (row["audit.action"], row["audit.grantee"], row["audit.relation"], row["audit.resource"]) for row in rows if row["audit.action"] in (WRITE, DELETE)
    )


def test_a_fresh_install_grants_the_estate_admin_git_declares_and_audits_each_tuple(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(admins=[f"{IDP}~alice"])

    estate.tick()

    alice = fga_ids.user_object(f"{IDP}~alice")
    assert _declared_writes(caplog) == [(WRITE, alice, "admin", ROOT), (WRITE, alice, "owner", ESTATE_WAREHOUSE)]
    assert {(alice, "admin", ROOT), (alice, "owner", ESTATE_WAREHOUSE)} <= estate.store.tuples()


def test_a_tick_on_an_estate_as_declared_changes_nothing(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(admins=[f"{IDP}~alice"], roles=[{"relation": "reclaimer", "principal": MAINTENANCE}])
    estate.tick()
    held = estate.store.tuples()
    caplog.clear()

    answer = estate.tick()

    assert (answer.grants_written, answer.grants_revoked, answer.failed) == (0, 0, [])
    assert (_declared_writes(caplog), estate.store.tuples()) == ([], held)


def test_another_estate_admin_in_git_moves_both_grants_and_the_audit_trail_names_each(estate: Estate, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    estate.declare(admins=[f"{IDP}~alice"])
    estate.tick()
    caplog.clear()
    estate.declare(admins=[f"{IDP}~carol"])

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


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> Exported:
    """What a catalog started after it exports of each count of what its timers and commits could not do."""
    exported = Exported()
    for module, instrument, name in (
        (declaration_converge, "_failed", "catalog.declaration_converge.failed"),
        (name_steps, "_failed", "catalog.name_steps.failed"),
        (commit_authors, "_unrecorded", "catalog.commit_authors.unrecorded"),
        (committed_files, "_unrecorded", "catalog.committed_files.unrecorded"),
    ):
        monkeypatch.setattr(module, instrument, exported.meter.create_counter(name))
    return exported


def test_an_estate_admin_whose_successor_could_not_be_granted_keeps_the_estate(exported: Exported, estate: Estate, monkeypatch: pytest.MonkeyPatch) -> None:
    """Alice is revoked only once Carol is granted. Otherwise a failed grant would leave nobody to administer the estate.

    An alert reads the increase of the count, which misses the first failure of a series that starts with it. So every
    step's series stands at 0 from the catalog's start.
    """
    estate.declare(admins=[f"{IDP}~alice"])
    estate.tick()
    alice, carol = fga_ids.user_object(f"{IDP}~alice"), fga_ids.user_object(f"{IDP}~carol")
    write = fga_writes.write_tuples

    async def refusing_carol(client: Any, tuples: list[fga_writes.ClientTuple], **kwargs: Any) -> Any:
        if any(t.user == carol for t in tuples):
            raise ServiceUnavailableError("the store did not answer")
        return await write(client, tuples, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", refusing_carol)
    estate.declare(admins=[f"{IDP}~carol"])

    answer = estate.tick()

    held = {(user, relation, obj) for user, relation, obj in estate.store.tuples() if obj in (ROOT, ESTATE_WAREHOUSE) and relation in ("admin", "owner")}
    assert (answer.grants_revoked, held) == (0, {(alice, "admin", ROOT), (alice, "owner", ESTATE_WAREHOUSE)})
    assert exported.points("catalog.declaration_converge.failed") == [
        ({"lance.catalog.step": step}, 2 if step == "grant" else 0)
        for step in ("grant", "read_declaration", "read_grants", "release", "revoke", "revoke_declaring_role", "revoke_own_roles")
    ]
    assert exported.points("catalog.name_steps.failed") == [({"lance.catalog.step": step}, 0) for step in ("create", "deregister", "register", "rename")]
    assert exported.points("catalog.commit_authors.unrecorded") == [({}, 0)]
    assert exported.points("catalog.committed_files.unrecorded") == [({}, 0)]


def _seeded_under_a_wider_model(estate: Estate, held: set[tuple[str, str]]) -> None:
    """Write `held` on the root under a model that also lets the members of a role be `operator`.

    Today's model refuses such a grant, and a store may still hold one from an older model.
    """
    model = copy.deepcopy(model_document())
    model.pop("id", None)
    estate_type = next(definition for definition in model["type_definitions"] if definition["type"] == "estate")
    estate_type["metadata"]["relations"]["operator"]["directly_related_user_types"].append({"type": "role", "relation": "assignee"})
    api = f"{estate.store.url}/stores/{estate.store.store_id}"
    wider = httpx.post(f"{api}/authorization-models", json=model, timeout=10).json()["authorization_model_id"]
    keys = [{"user": user, "relation": relation, "object": ROOT} for user, relation in sorted(held)]
    written = httpx.post(f"{api}/write", json={"writes": {"tuple_keys": keys}, "authorization_model_id": wider}, timeout=10)
    assert written.status_code == 200, written.text


def _may_declare_projects(estate: Estate, user: str) -> bool:
    api = f"{estate.store.url}/stores/{estate.store.store_id}"
    asked = {"tuple_key": {"user": user, "relation": "can_declare_projects", "object": ROOT}, "authorization_model_id": estate.store.model_id}
    return httpx.post(f"{api}/check", json=asked, timeout=10).json()["allowed"]


_RELEASE, _PIPELINE_USER = fga_ids.user_object(MAINTENANCE), fga_ids.user_object(PIPELINE)
_DECLARING, _STRAY = fga_ids.user_object(OPERATOR), fga_ids.user_object(f"{IDP}~mallory")
#: The account the chart gives the operator's role to next.
SUCCESSOR = "kubernetes~system:serviceaccount:rask-operator:rask-operator-next"


@pytest.mark.parametrize(
    ("held", "declared", "refused", "kept"),
    [
        # Neither `reconciler` nor `decider` is declared. The pipeline is not the release's, and somebody granted it its
        # role at a door, so that one stays.
        pytest.param(
            {(_RELEASE, "reconciler"), (_RELEASE, "reclaimer"), (_PIPELINE_USER, "decider")},
            {"relation": "reclaimer", "principal": MAINTENANCE},
            None,
            {(_RELEASE, "reclaimer"), (_PIPELINE_USER, "decider")},
            id="a-machine-role-of-the-release",
        ),
        # Only the chart may give `operator`, so anybody else who holds it loses it.
        pytest.param(
            {(_DECLARING, "operator"), (_STRAY, "operator"), ("role:x#assignee", "operator")},
            {"relation": "operator", "principal": OPERATOR},
            None,
            {(_DECLARING, "operator")},
            id="the-declaring-role-held-by-whom-git-does-not-name",
        ),
        # The grant to the successor fails, so the holder keeps the role until it succeeds.
        pytest.param(
            {(_DECLARING, "operator")},
            {"relation": "operator", "principal": SUCCESSOR},
            fga_ids.user_object(SUCCESSOR),
            {(_DECLARING, "operator")},
            id="the-declaring-role-moved-to-a-successor-not-yet-granted",
        ),
    ],
)
def test_a_root_role_git_does_not_declare_is_taken_where_git_owns_it_and_stands_where_a_door_granted_it(  # noqa: PLR0913 — the case and the fixtures
    estate: Estate,
    monkeypatch: pytest.MonkeyPatch,
    held: set[tuple[str, str]],
    declared: dict[str, str],
    refused: str | None,
    kept: set[tuple[str, str]],
) -> None:
    _seeded_under_a_wider_model(estate, held)
    write = fga_writes.write_tuples

    async def refusing(client: Any, tuples: list[fga_writes.ClientTuple], **kwargs: Any) -> Any:
        if any(t.user == refused for t in tuples):
            raise ServiceUnavailableError("the store did not answer")
        return await write(client, tuples, **kwargs)

    monkeypatch.setattr(fga_writes, "write_tuples", refusing)
    estate.declare(roles=[declared])

    estate.tick()

    records = {(record.user, record.relation) for record in (tuple_migrations.record_of(m, root=ROOT) for m in tuple_migrations.MIGRATIONS)}
    on_the_root = {(user, relation) for user, relation, obj in estate.store.tuples() if obj == ROOT}
    # Empty in the cases where nobody loses `operator`, which then check only the grants.
    strays = sorted(user for user, relation in held - kept if relation == "operator" and user.startswith("user:"))
    assert (on_the_root, [user for user in strays if _may_declare_projects(estate, user)]) == (kept | records, [])


@pytest.mark.parametrize(
    "granted",
    [
        pytest.param({"admins": [PIPELINE]}, id="a-machine-administers-the-estate"),
        pytest.param({"roles": [{"relation": "reclaimer", "principal": f"{IDP}~alice"}]}, id="a-person-holds-a-machine-role"),
        pytest.param({"roles": [{"relation": "admin", "principal": MAINTENANCE}]}, id="a-role-that-is-no-machine-role"),
    ],
)
def test_a_declaration_granting_what_it_may_not_converges_nothing(estate: Estate, granted: dict[str, Any]) -> None:
    estate.store.write((fga_ids.user_object(MAINTENANCE), "reconciler", ROOT))
    held = estate.store.tuples()
    estate.declare(**granted)

    answer = estate.tick()

    assert (answer.failed, estate.store.tuples()) == (["read_declaration"], held)


def test_a_stack_that_authenticates_nobody_still_refuses_a_re_post_of_a_warehouse_git_declares(open_estate: Estate) -> None:
    seeding.put_warehouse(open_estate.database_url, {"id": "acme", "project": "acme", "bucket": "acme-bucket", "managed_by": "git"})
    before = open_estate.record("acme")

    refused = open_estate.client.post("/management/v1/warehouses", json={"id": "acme", "project": "acme", "bucket": "acme-bucket", "protected": True})

    assert (refused.status_code, refused.json()["code"], open_estate.record("acme")) == (403, 15, before), refused.text


def _adopted_acme(estate: Estate) -> tuple[dict[str, str], dict[str, str]]:
    """Alice makes project and warehouse `acme`, and the operator takes them over. Returns the headers of both."""
    alice = _made_acme(estate)
    estate.declare(roles=[{"relation": "operator", "principal": OPERATOR}])
    estate.tick()
    operator = estate.declaring_identity()
    adopted = [
        estate.client.post("/management/v1/projects", json={"id": "acme", "managed_by": "git", "adopt": True}, headers=operator),
        estate.client.post(
            "/management/v1/warehouses", json={"id": "acme", "project": "acme", "bucket": "acme-bucket", "managed_by": "git", "adopt": True}, headers=operator
        ),
    ]
    assert [answer.status_code for answer in adopted] == [200, 200], [answer.text for answer in adopted]
    return alice, operator


def test_a_tick_releases_nothing_where_git_names_a_declaring_identity(estate: Estate) -> None:
    """The declaration never lists what the operator marks, so that alone must not be a reason to unlock it."""
    alice, _ = _adopted_acme(estate)
    estate.declare(roles=[{"relation": "operator", "principal": OPERATOR}])

    answer = estate.tick()

    project = estate.client.get("/management/v1/projects/acme", headers=alice).json()
    assert (answer.released, answer.failed) == ([], [])
    assert (project["managed_by"], (estate.record("acme") or {}).get("managed_by")) == ("git", "git")


def test_what_the_declaring_identity_marked_is_released_to_its_doors_once_git_names_no_declaring_identity(estate: Estate) -> None:
    """Only the operator may change what it marked, so without an operator nobody could.

    The project's admin gets it all back, and the grants the operator made with it. The estate's admin can then also
    offboard the pipeline, which held one of those grants.
    """
    estate.declare(roles=[{"relation": "operator", "principal": OPERATOR}])
    alice, operator = _adopted_acme(estate)
    roles = "/management/v1/projects/acme/roles"
    made = estate.client.post(roles, json={"name": "analysts", "managed_by": "git"}, headers=operator)
    granted = [
        estate.client.put("/management/v1/projects/acme/members", json={"user": f"{IDP}~carol", "relation": "member"}, headers=operator),
        estate.client.post("/management/v1/warehouse/acme/access/grant", json={"user": PIPELINE, "relation": "reader"}, headers=operator),
    ]
    estate.declare()

    answer = estate.tick()

    role = made.json()["id"]
    filled = estate.client.put(f"{roles}/{role}/assignees", json={"user": f"{IDP}~bob"}, headers=alice)
    deactivated = estate.client.post("/management/v1/warehouses/acme/deactivate", headers=alice)
    members = estate.client.get("/management/v1/projects/acme/members", headers=alice).json()["members"]
    offboarded = estate.client.delete(f"/management/v1/access/principals/{PIPELINE}", headers=alice)
    assert [answer.status_code for answer in granted] == [200, 200], [answer.text for answer in granted]
    assert (made.status_code, sorted(answer.released), answer.failed) == (201, sorted(["project:acme", "warehouse:acme", f"role:{role}"]), [])
    assert [(m["user"], m["managed_by"]) for m in members if m["relation"] == "member"] == [(fga_ids.user_object(f"{IDP}~carol"), "self")]
    assert offboarded.status_code == 200, offboarded.text
    assert (filled.status_code, filled.json()["managed_by"]) == (200, "self")
    assert (deactivated.status_code, deactivated.json().get("status")) == (200, "deactivated"), deactivated.text


def test_the_declaring_identitys_revoke_takes_back_only_a_rung_it_granted_and_a_tick_takes_none_of_them(estate: Estate) -> None:
    """A grant somebody made before the operator made the same one is theirs, and the operator's revoke leaves it.

    So is a grant made after somebody revoked the operator's, and one on a project or warehouse `beta` that was deleted
    and made again. The catalog's timer revokes none of these grants, whoever made them.
    """
    estate.declare(roles=[{"relation": "operator", "principal": OPERATOR}])
    alice, operator = _adopted_acme(estate)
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
    members_of_acme = {user for user, relation, obj in estate.store.tuples() if (relation, obj) == ("member", "project:acme")}
    assert members_of_acme == {fga_ids.user_object(f"{IDP}~{person}") for person in ("bob", "dave")}


def _pipeline_holds(estate: Estate) -> set[tuple[str, str]]:
    return {(relation, obj) for user, relation, obj in estate.store.tuples() if user == fga_ids.user_object(PIPELINE)}
