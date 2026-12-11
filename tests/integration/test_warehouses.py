"""#3-A — the warehouse admin control-plane API over the app (our layer only; boto3 provision mocked).

Reuses the shared ``client`` fixture (mocked namespace backend). ``control_root`` points at a LOCAL temp
dir so the registry round-trips on the local FS with no object storage. Covers: create → list → get
(feature on, FGA off) and the Unsupported answer when the feature is disabled. Who may act on a warehouse is decided by
the real model in `services/catalog/tests/test_a_door_the_router_leaves_open_decides_for_itself.py`.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError
from fastapi.testclient import TestClient
from lance_namespace import DescribeNamespaceRequest, LanceNamespace, ListNamespacesRequest, connect
from moto.core.models import DEFAULT_ACCOUNT_ID
from moto.s3.models import s3_backends
from pydantic import SecretStr

from catalog.api.dependencies import get_vendor, request_settings
from catalog.api.v1.endpoints import warehouses as wh_ep
from catalog.core.config import Settings
from catalog.core.vending import EncryptionAtRest, SessionTier, VendedSession, build_session_policy, split_s3_location
from catalog.services import warehouses as wh_svc
from lakehouse.database import SCHEMA
from lakehouse.naming import UUID_PROPERTY
from lakehouse.storage.credential import S3KeyPair
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import catalog_settings
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase
from tests.store_answers import answered


def _settings(tmp_path: Any, store: str, *, reserved: str = "") -> Settings:
    return catalog_settings(impl="dir", root="s3://lance-catalog", s3_endpoint=store, control_root=f"file://{tmp_path}", reserved_buckets=reserved)


def _catalog(settings: Settings, bucket: str) -> LanceNamespace:
    """The directory catalog at the root of ``bucket``, opened as the catalog opens a warehouse's."""
    return connect("dir", settings.namespace_properties(root=f"s3://{bucket}"))


def _mk_projects(client: TestClient, *project_ids: str) -> None:
    """Mint the tenants a test needs, through the REAL door (Decision 1: a warehouse requires an
    EXISTING project, and POST /management/v1/projects is the one way to make one). FGA is off in this suite, so
    the estate gate no-ops and the registry record is the whole effect — which is exactly the layer
    these tests exercise. Attacker tenants (`evil`) are minted too: Mallory legitimately owns her own
    project; what she must NOT be able to do is claim someone else's bucket or warehouse id."""
    for project_id in project_ids:
        resp = client.post("/management/v1/projects", json={"id": project_id})
        assert resp.status_code == 200, f"project {project_id}: {resp.text}"


def _project_row(database_url: str, row_id: str, created_at: datetime) -> None:
    seeding.put_project(database_url, {"id": row_id, "created_at": created_at})


def _warehouse_row(database_url: str, row_id: str, created_at: datetime) -> None:
    seeding.put_warehouse(database_url, {"id": row_id, "project": "acme", "created_at": created_at})


@pytest.mark.parametrize(
    ("door", "table", "put", "key"),
    [
        pytest.param("/management/v1/projects", "projects", _project_row, "project", id="projects"),
        pytest.param("/management/v1/warehouses", "warehouses", _warehouse_row, "id", id="warehouses"),
    ],
)
def test_a_registry_listing_pages_by_creation_and_id_reading_one_page_of_rows(  # noqa: PLR0913 — the fixtures and the case
    client: TestClient, catalog_database: PostgresDatabase, door: str, table: str, put: Callable[[str, str, datetime], None], key: str
) -> None:
    """[[LH-617]] A registry's listing reads a page by its key, from the page's token on: the rows it serves and one more,
    which tells whether any remain, and never the registry whole. Two rows created at the same instant are ordered by
    id, and a page ending between them resumes at the second."""
    created = [datetime(2026, 7, day, tzinfo=UTC) for day in (1, 2, 2, 3, 4)]
    for row_id, at in zip(["r-c", "r-b", "r-a", "r-d", "r-e"], created, strict=True):
        put(catalog_database.url, row_id, at)
    pages: list[list[str]] = []
    rows: list[list[int]] = []
    token: str | None = None

    for _ in range(4):
        with statements_naming(f"{SCHEMA}.{table}") as ran:
            answer = client.get(door, params={"limit": 2, **({"page_token": token} if token else {})})
        assert answer.status_code == 200, answer.text
        pages.append([item[key] for item in answer.json()[table]])
        rows.append([statement.rows for statement in ran])
        if (token := answer.json().get("page_token")) is None:
            break

    assert (pages, rows) == ([["r-c", "r-a"], ["r-b", "r-d"], ["r-e"]], [[3], [3], [1]])


def test_create_list_get_warehouse(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")

    # A new warehouse declared primary is primary from its first write, as its project's routing reads it ([[LH-548]]);
    # one declaring no protection carries none, so the answer omits it rather than stating `false`.
    resp = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "primary": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["id"], body["bucket"], body["root_uri"], body.get("primary"), "protected" in body) == ("wh-a", "wh-a", "s3://wh-a", True, False)
    # Its bucket is provisioned, and its directory catalog holds the warehouse's own row with a uuid, the parent every
    # name beneath it needs ([[LH-593]]).
    rows = _catalog(s, "wh-a").list_namespaces(ListNamespacesRequest(id=[])).namespaces
    described = _catalog(s, "wh-a").describe_namespace(DescribeNamespaceRequest(id=["wh-a"])).properties or {}
    assert (rows, UUID_PROPERTY in described) == (["wh-a"], True)

    listed = client.get("/management/v1/warehouses")
    assert listed.status_code == 200
    assert "wh-a" in [w["id"] for w in listed.json()["warehouses"]]

    got = client.get("/management/v1/warehouses/wh-a")
    assert got.status_code == 200
    assert (got.json()["bucket"], got.json().get("primary")) == ("wh-a", True)
    # A re-POST naming no mark leaves the one standing: a reconciler re-applying a declaration demotes nothing.
    again = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})
    assert (again.status_code, again.json().get("primary")) == (200, True), again.text


def test_a_project_holding_warehouses_refuses_its_delete_naming_each_one(
    client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deletes are bottom-up: a project holding warehouses refuses 409 and names
    each one with the door that empties it, never another tenant's, and the refusal removes nothing."""
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "globex")
    for warehouse, project in (("wh-b", "acme"), ("wh-a", "acme"), ("wh-g", "globex")):
        made = client.post("/management/v1/warehouses", json={"id": warehouse, "project": project})
        assert made.status_code == 200, made.text

    refused = client.delete("/management/v1/projects/acme")

    detail = refused.json()["detail"]
    assert (refused.status_code, refused.json()["code"]) == (409, 3), refused.text
    assert ("wh-a" in detail, "wh-b" in detail, "wh-g" in detail, "DELETE /management/v1/warehouses/" in detail) == (True, True, False, True), detail
    assert client.get("/management/v1/projects/acme").status_code == 200, "a refusal removes nothing"


def test_an_empty_project_is_retired_with_no_grant_to_revoke(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    """With authorization off the delete revokes nothing and answers so: a count of grants it never revoked would be a
    record of a revocation that did not happen."""
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")

    retired = client.delete("/management/v1/projects/acme")

    assert (retired.status_code, retired.json()) == (200, {"project": "acme", "tuples_revoked": 0})
    assert client.get("/management/v1/projects/acme").status_code == 404


class _VendingStore:
    """An object store reached with vended credentials, which judges each request by the session policy the catalog
    built for the credential, or ignores one part of it.

    ``ignores`` names the part: ``scope`` is a store that takes the inline session policy and drops it, so every key is
    reachable; ``allow-list`` one that reduces the policy to its prefix, so a writer puts anything under the table;
    ``deny`` one that evaluates Allows alone, so a writer puts the final manifest only the catalog may;
    ``conditional-put`` one on which two writers both commit one Lance version; ``write-tier`` one that answers a
    writer's credential nothing at all. Its role holds no grant on any KMS key, so it refuses every write encrypting
    with one. It fails as the S3 client fails: a refusal is a ``ClientError`` carrying its status and code, a request
    never answered a transport error.
    """

    def __init__(self, *, ignores: str | None) -> None:
        self.ignores = ignores
        self.bucket = ""
        #: The session policy of each credential vended, by the tier it was vended at, and the prefix it was vended for.
        self.policies: dict[str, dict[str, Any]] = {}
        self.prefixes: dict[str, str] = {}
        self.keys: dict[str, bytes] = {}

    def signed_as(self, tier: str) -> _Signed:
        """The store as a client holding the ``tier`` credential reaches it."""
        return _Signed(self, tier)

    def admits(self, tier: str, action: str, key: str) -> bool:
        """Whether this store lets the ``tier`` credential do ``action`` on ``key``: IAM's own rule, an Allow that
        matches and no Deny that does, less whatever the store ignores."""
        if self.ignores == "scope":
            return True
        if self.ignores == "allow-list" and key.startswith(self.prefixes[tier] + "/"):
            allowed = True
        else:
            allowed = self._stated(tier, "Allow", action, key)
        return allowed and (self.ignores == "deny" or not self._stated(tier, "Deny", action, key))

    def _stated(self, tier: str, effect: str, action: str, key: str) -> bool:
        arn = f"arn:aws:s3:::{self.bucket}/{key}"
        for statement in self.policies[tier]["Statement"]:
            resources = statement["Resource"] if isinstance(statement["Resource"], list) else [statement["Resource"]]
            if statement["Effect"] == effect and action in statement["Action"] and any(fnmatchcase(arn, resource) for resource in resources):
                return True
        return False


class _Signed:
    """One credential's reach into a :class:`_VendingStore`."""

    def __init__(self, store: _VendingStore, tier: str) -> None:
        self._store = store
        self._tier = tier

    def _check(self, action: str, key: str) -> None:
        if self._tier == "write" and self._store.ignores == "write-tier":
            raise EndpointConnectionError(endpoint_url="http://store:9000")
        if not self._store.admits(self._tier, action, key):
            raise answered(403, "AccessDenied")

    def put_object(  # noqa: N803 — boto3's casing
        self, *, Bucket: str, Key: str, Body: bytes, IfNoneMatch: str | None = None, SSEKMSKeyId: str | None = None, **_sse: object
    ) -> dict[str, Any]:
        self._check("s3:PutObject", Key)
        if SSEKMSKeyId is not None:
            raise answered(403, "AccessDenied")
        if IfNoneMatch is not None and self._store.ignores != "conditional-put" and Key in self._store.keys:
            raise answered(412, "PreconditionFailed")
        self._store.keys[Key] = Body
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self._check("s3:GetObject", Key)
        if Key not in self._store.keys:
            raise answered(404, "NoSuchKey")
        return {"Body": self._store.keys[Key]}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self._check("s3:DeleteObject", Key)
        self._store.keys.pop(Key, None)
        return {}


class _ScopedVendor:
    """Vends a credential keyed by the tier asked, under the session policy the catalog builds for that tier and
    prefix, which it hands the store; `unreachable` is an STS that is down."""

    def __init__(self, store: _VendingStore, *, unreachable: bool, encrypts_with: str | None) -> None:
        self.store = store
        self.unreachable = unreachable
        self.encrypts_with = encrypts_with

    def vend(self, *, table_location: str, tier: SessionTier, **_kw: Any) -> VendedSession:
        if self.unreachable:
            raise ConnectionError("STS endpoint unreachable")
        bucket, prefix = split_s3_location(table_location)
        self.store.bucket, self.store.prefixes[tier] = bucket, prefix
        self.store.policies[tier] = build_session_policy(bucket, prefix, tier)
        encryption = EncryptionAtRest() if self.encrypts_with is None else EncryptionAtRest(algorithm="aws:kms", kms_key_id=self.encrypts_with)
        return VendedSession(
            key_pair=S3KeyPair(access_key_id=tier, secret_access_key=SecretStr("s")),
            endpoint="http://store:9000",
            region="us-east-1",
            encryption=encryption,
            expires_at_millis=1,
        )


@pytest.mark.parametrize(
    ("ignores", "unreachable", "encrypts_with", "status", "code", "named"),
    [
        pytest.param("scope", False, None, 400, 13, "write_outside_refused, final_manifest_refused, ref_put_refused", id="store-ignores-scope"),
        pytest.param("conditional-put", False, None, 400, 13, "conditional_put_refused", id="store-ignores-conditional-put"),
        pytest.param("deny", False, None, 400, 13, "final_manifest_refused", id="store-ignores-the-write-tiers-deny"),
        pytest.param("allow-list", False, None, 400, 13, "ref_put_refused", id="store-reduces-the-policy-to-its-prefix"),
        pytest.param("write-tier", False, None, 503, 17, None, id="write-tier-stages-nothing"),
        pytest.param(None, True, None, 503, 17, None, id="sts-unreachable"),
        pytest.param(None, False, None, 200, None, None, id="store-conforms"),
        pytest.param(
            None,
            False,
            "arn:aws:kms:eu-north-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
            400,
            13,
            "encrypted_write",
            id="store-refuses-the-vended-kms-key",
        ),
    ],
)
def test_a_warehouse_is_routable_only_on_a_store_that_passes_the_storage_probe(  # noqa: PLR0913 — the fixtures and the case
    client: TestClient,
    catalog_database: PostgresDatabase,
    tmp_path: Any,
    moto_url: str,
    monkeypatch: pytest.MonkeyPatch,
    ignores: str | None,
    unreachable: bool,
    encrypts_with: str | None,
    status: int,
    code: int | None,
    named: str | None,
) -> None:
    """Every Lance commit rests on the store refusing a second conditional put, and every vended credential on
    it honouring the session policy. A warehouse on a store that ignores either must not become routable, so the
    create runs the probe before it writes the registry record ([[LH-481]], ADR 0089). A store that broke a
    guarantee is the request's problem (InvalidInput, 13); a probe that could not reach the store learned
    nothing and asks for a retry (ServiceUnavailable, 17). A store refusing the encryption its vends name, its role
    holding no grant on the KMS key, broke a guarantee every writer needs ([[LH-262]]). Managed versioning rests on the
    store refusing a writer's credential the final manifest and every ref (ADR 0157), so a store that evaluates the
    write tier's Allows and not its Deny, or reduces its policy to a prefix, is refused too ([[LH-511]]); a write tier
    that could stage nothing was never asked, so it is a retry. The store judges each request by the policy the catalog
    built, so a probe key no statement of that policy matches as the claim needs fails here. A store's refusal names its
    check."""
    vending = _VendingStore(ignores=ignores)
    monkeypatch.setattr(wh_ep.storage_probe, "s3_client", lambda *a, **k: vending.signed_as(k["key_pair"].access_key_id))
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[get_vendor] = lambda: _ScopedVendor(vending, unreachable=unreachable, encrypts_with=encrypts_with)
    _mk_projects(client, "acme")

    resp = client.post("/management/v1/warehouses", json={"id": "wh-p", "project": "acme"})

    registered = seeding.read_warehouse(catalog_database.url, "wh-p") is not None
    assert (resp.status_code, registered) == (status, status == 200), resp.text
    if code is not None:
        assert (resp.headers["content-type"], resp.json()["code"]) == ("application/problem+json", code), resp.text
    if named is not None:
        assert f"({named})" in resp.json()["detail"], resp.text
    assert vending.keys == {}, f"the probe left objects in the warehouse's bucket: {sorted(vending.keys)}"


def test_create_warehouse_cross_project_collision_409(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Cross-tenant takeover guard (audit F1): an admin of a DIFFERENT project must NOT re-register an
    # existing warehouse id under their project (which would ADD their project's read-cascade over the
    # victim's tables). A same-project re-create stays idempotent for the partial-failure retry path.
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "evil")
    assert client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "acme"}).status_code == 200
    r = client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "evil"})
    assert r.status_code == 409, r.text
    assert client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "acme"}).status_code == 200


def test_create_warehouse_bucket_claimed_by_another_warehouse_409(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Mallory layer 1 (audit 2026-07-23): the bucket is caller-chosen and provisioning an EXISTING bucket
    # is a silent no-op, so a rival project could register its OWN warehouse id over the victim's bucket —
    # then set a project policy governing (and destroying version history in) the victim's data. A bucket backs one
    # warehouse (R14), so a second warehouse on it is refused 409 before any bucket is provisioned or probed, its
    # project's or another's.
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "evil")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "bucket": "acme-wh"}).status_code == 200
    rival = client.post("/management/v1/warehouses", json={"id": "wh-evil", "project": "evil", "bucket": "acme-wh"})
    same = client.post("/management/v1/warehouses", json={"id": "wh-a2", "project": "acme", "bucket": "acme-wh"})
    assert ((rival.status_code, rival.json()["code"]), (same.status_code, same.json()["code"])) == ((409, 2), (409, 2)), (rival.text, same.text)


def test_create_warehouse_reserved_bucket_refused(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Mallory layer 1b: the shared catalog root bucket (settings.root) and the platform's buckets
    # (LANCE_RESERVED_BUCKETS, populated by the chart from objectStore.buckets) are platform storage — no
    # project may register a warehouse over them.
    provisioned: list[str] = []
    monkeypatch.setattr(wh_svc, "provision_bucket", lambda bucket, so, **claim: provisioned.append(bucket))
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url, reserved="lance-source")
    _mk_projects(client, "evil")
    for bucket in ("lance-catalog", "lance-source"):  # the shared root + a configured zone bucket
        r = client.post("/management/v1/warehouses", json={"id": "wh-evil", "project": "evil", "bucket": bucket})
        assert r.status_code == 400, r.text
    assert provisioned == []  # refused before any bucket/registry/FGA side effect


def test_explicit_bucket_name(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")
    resp = client.post("/management/v1/warehouses", json={"id": "wh-b", "project": "acme", "bucket": "tenant-b-data"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["root_uri"] == "s3://tenant-b-data"


def test_invalid_id_rejected_400(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")
    # Uppercase + underscore is not a DNS-safe bucket fragment → 400 (never a malformed bucket create).
    assert client.post("/management/v1/warehouses", json={"id": "Bad_Name", "project": "acme"}).status_code == 400


def test_recreate_does_not_reactivate_a_deactivated_warehouse(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # AUDIT #1: an idempotent re-create (GitOps reconcile / retry) must NOT silently lift a quarantine. The
    # mutable lifecycle fields (status, created_at) are carried forward on a same-project re-create;
    # reactivation goes ONLY through /activate.
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")
    created = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})
    assert created.status_code == 200
    created_at = created.json()["created_at"]
    assert client.post("/management/v1/warehouses/wh-a/deactivate").json()["status"] == "deactivated"

    re = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})  # idempotent re-create
    assert re.status_code == 200
    assert re.json()["status"] == "deactivated", "re-create silently REACTIVATED a quarantined warehouse"
    assert re.json()["created_at"] == created_at, "re-create reset created_at"


@pytest.mark.parametrize(
    ("armed", "declared", "protected"),
    [
        pytest.param(False, {"protected": True}, True, id="naming-true-arms-it"),
        pytest.param(True, {}, True, id="naming-nothing-carries-it"),
        pytest.param(True, {"protected": False}, None, id="naming-false-clears-it"),
    ],
)
def test_a_re_create_applies_the_protection_it_names_and_carries_it_when_it_names_none(
    client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch, armed: bool, declared: dict[str, bool], protected: bool | None
) -> None:
    """[[LH-548]] The create door is a declaration a reconciler re-POSTs, so it converges on the protection it names
    either way, and a re-POST naming none leaves it as it stands: absent carried forward, never read as `false`."""
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "protected": armed}).status_code == 200

    answer = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"} | declared)

    assert (answer.status_code, answer.json().get("protected")) == (200, protected)


def test_a_warehouse_declared_protected_refuses_its_delete(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The protection a create declares is the flag the delete door's guard reads (#123), so even a purging delete is
    refused 409 code 3, naming `force=true`, before anything irreversible: the warehouse stands and no byte is purged."""
    purged: list[str] = []
    monkeypatch.setattr(wh_svc, "purge_bucket", lambda bucket, so, *, before_each_delete: purged.append(bucket) or 0)
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "protected": True}).status_code == 200

    refused = client.delete("/management/v1/warehouses/wh-a", params={"purge_bucket": "true"})

    problem = refused.json()
    assert (refused.status_code, refused.headers["content-type"], problem["code"], "force=true" in problem["detail"]) == (
        409,
        "application/problem+json",
        3,
        True,
    )
    assert (client.get("/management/v1/warehouses/wh-a").status_code, purged) == (200, [])


def test_a_warehouse_deleted_with_its_bytes_kept_holds_its_bucket_until_it_comes_back_or_its_bytes_go(
    client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain delete keeps the bucket's bytes, so the deleted warehouse keeps the bucket (ADR 0230 §1): no other
    warehouse is registered on it, the project that owns it is not deleted from under it, and only the same warehouse,
    its id, project and bucket, comes back on it. A delete that purges the bucket ends the warehouse, and another project
    may then register the bucket, which the purge removed with its mark."""
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "globex")
    assert client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "kept-bkt"}).status_code == 200
    assert client.delete("/management/v1/warehouses/wh-kept").status_code == 200

    gone = client.get("/management/v1/warehouses/wh-kept").status_code
    rival = client.post("/management/v1/warehouses", json={"id": "wh-g1", "project": "globex", "bucket": "kept-bkt"})
    beside = client.post("/management/v1/warehouses", json={"id": "wh-two", "project": "acme", "bucket": "kept-bkt"})
    moved = client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "other-bkt"})
    retired = client.delete("/management/v1/projects/acme")
    back = client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "kept-bkt"})
    purged = client.delete("/management/v1/warehouses/wh-kept", params={"purge_bucket": "true"})
    # S3 removes a bucket's tags with the bucket; moto keeps them by the bucket's ARN past its delete
    # (`moto/s3/models.py`: `delete_bucket` pops the bucket, `put_bucket_tagging` keys the tagger by ARN), so a bucket
    # made again under the name would read the purged warehouse's mark. Dropped here as the store drops them.
    s3_backends[DEFAULT_ACCOUNT_ID]["aws"].tagger.delete_all_tags_for_resource("arn:aws:s3:::kept-bkt")
    adopted = client.post("/management/v1/warehouses", json={"id": "wh-g1", "project": "globex", "bucket": "kept-bkt"})

    answers = [(answer.status_code, answer.json().get("code")) for answer in (rival, beside, moved, retired, back, purged, adopted)]
    expected = [(409, 2), (409, 2), (409, 2), (409, 3), (200, None), (200, None), (200, None)]
    assert (gone, answers, retired.json().get("holds")) == (404, expected, ["wh-kept"]), [
        answer.text for answer in (rival, beside, moved, retired, back, purged, adopted)
    ]


def test_a_replayed_delete_answers_the_first_one_and_leaves_a_warehouse_registered_since(
    client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delete sent again under its `Idempotency-Key` is answered with the first one's response and deletes nothing: a
    warehouse registered under the id since is another warehouse, which the replay would otherwise purge."""
    purged: list[str] = []
    monkeypatch.setattr(wh_svc, "purge_bucket", lambda bucket, so, *, before_each_delete: purged.append(bucket) or 0)
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")
    keyed = {"Idempotency-Key": "6a1c9d5e-0f3b-4c2a-8e7d-1b2c3d4e5f70"}
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"}).status_code == 200

    first = client.delete("/management/v1/warehouses/wh-a", params={"purge_bucket": "true"}, headers=keyed)
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"}).status_code == 200
    again = client.delete("/management/v1/warehouses/wh-a", params={"purge_bucket": "true"}, headers=keyed)

    assert (first.status_code, again.status_code, again.json()) == (200, 200, first.json()), again.text
    assert (client.get("/management/v1/warehouses/wh-a").status_code, purged) == (200, ["wh-a"])


def test_a_purge_that_fails_is_finished_by_the_same_call_again(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The warehouse's record goes after its bucket's purge, so a purge that fails answers PartiallyAppliedError with the
    warehouse still standing, and the same call issued again purges the bucket and removes the warehouse."""
    purged: list[str] = []

    def _a_store_that_fails_once(bucket: str, _so: object, *, before_each_delete: Callable[[], None]) -> int:
        before_each_delete()
        purged.append(bucket)
        if len(purged) == 1:
            raise OSError("the store did not answer the purge")
        return 3

    monkeypatch.setattr(wh_svc, "purge_bucket", _a_store_that_fails_once)
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"}).status_code == 200

    failed = client.delete("/management/v1/warehouses/wh-a", params={"purge_bucket": "true"})
    standing = client.get("/management/v1/warehouses/wh-a").status_code
    again = client.delete("/management/v1/warehouses/wh-a", params={"purge_bucket": "true"})

    assert (failed.status_code, failed.json().get("partial"), standing) == (503, True, 200), failed.text
    assert (again.status_code, again.json().get("objects_purged"), purged) == (200, 3, ["wh-a", "wh-a"]), again.text
    assert client.get("/management/v1/warehouses/wh-a").status_code == 404


def test_deactivate_missing_warehouse_404(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    assert client.post("/management/v1/warehouses/ghost/deactivate").status_code == 404
