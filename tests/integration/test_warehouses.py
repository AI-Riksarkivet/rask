"""Projects and warehouses through their doors, with the buckets on moto and authorization off."""

import uuid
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
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import app_of
from tests.catalog_settings import catalog_settings
from tests.database_statements import statements_naming
from tests.postgres_server import PostgresDatabase
from tests.store_answers import answered


def _settings(tmp_path: Any, store: str, *, reserved: str = "") -> Settings:
    return catalog_settings(impl="dir", root="s3://lance-catalog", s3_endpoint=store, control_root=f"file://{tmp_path}", reserved_buckets=reserved)


def _catalog(settings: Settings, bucket: str) -> LanceNamespace:
    """Lance's own namespace in the root of `bucket`, read past the catalog."""
    return connect("dir", settings.namespace_properties(root=f"s3://{bucket}"))


def _mk_projects(client: TestClient, *project_ids: str) -> None:
    """Make the projects. A warehouse needs one that exists."""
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
    """A page of two reads three rows, the third to know whether more are left.

    `r-a` and `r-b` were created at the same instant and are ordered by id. A page ends between them.
    """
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


def test_create_list_get_warehouse(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")

    resp = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["id"], body["bucket"], body["root_uri"], "protected" in body) == ("wh-a", "wh-a", "s3://wh-a", False)
    # This estate keeps no drop, so a warehouse that sets nothing destroys what is dropped in it.
    assert (body.get("delete_profile"), body.get("effective_delete_profile")) == (None, {"mode": "hard"})
    # The new bucket holds a namespace for the warehouse itself, the parent of every name in it.
    rows = _catalog(s, "wh-a").list_namespaces(ListNamespacesRequest(id=[])).namespaces
    described = _catalog(s, "wh-a").describe_namespace(DescribeNamespaceRequest(id=["wh-a"])).properties or {}
    assert (rows, UUID_PROPERTY in described) == (["wh-a"], True)

    listed = client.get("/management/v1/warehouses")
    assert listed.status_code == 200
    assert "wh-a" in [w["id"] for w in listed.json()["warehouses"]]

    got = client.get("/management/v1/warehouses/wh-a")
    assert (got.status_code, got.json()) == (200, body)


def test_a_project_holding_warehouses_refuses_its_delete_naming_each_one(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    """A protected project is refused with the same code, so a client tells the two apart by the problem's type.

    `holds` lists what to delete first. Warehouses of another project must not show in the answer.
    """
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "globex")
    for warehouse, project in (("wh-b", "acme"), ("wh-a", "acme"), ("wh-g", "globex")):
        made = client.post("/management/v1/warehouses", json={"id": warehouse, "project": project})
        assert made.status_code == 200, made.text

    refused = client.delete("/management/v1/projects/acme")

    problem = refused.json()
    detail = problem["detail"]
    assert (refused.status_code, problem["code"], problem["type"], sorted(problem["holds"])) == (
        409,
        3,
        "https://lance.org/problems/containerholdserror",
        ["wh-a", "wh-b"],
    ), refused.text
    assert ("wh-a" in detail, "wh-b" in detail, "wh-g" in detail, "DELETE /management/v1/warehouses/" in detail) == (True, True, False, True), detail
    assert client.get("/management/v1/projects/acme").status_code == 200, "a refusal removes nothing"


def test_an_empty_project_is_retired_with_no_grant_to_revoke(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    """With authorization off there are no grants, and the answer must not claim to have revoked any."""
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")

    retired = client.delete("/management/v1/projects/acme")

    assert (retired.status_code, retired.json()) == (200, {"project": "acme", "tuples_revoked": 0})
    assert client.get("/management/v1/projects/acme").status_code == 404


class _VendingStore:
    """An object store that checks each request against the policy the catalog built for its credential, less one part.

    `ignores` names that part:

    - `scope`: the whole policy, so every key is within reach.
    - `allow-list`: which keys under the table are allowed, so a writer may put any of them.
    - `deny`: the refusals, so a writer may put the final manifest, which only the catalog may.
    - `conditional-put`: put-if-absent, so two writers can commit the same version.
    - `write-tier`: nothing is ignored, and a writer's request gets no answer.

    It refuses every write encrypted with a KMS key.
    """

    def __init__(self, *, ignores: str | None) -> None:
        self.ignores = ignores
        self.bucket = ""
        #: The policy and the prefix of each credential given, by its tier.
        self.policies: dict[str, dict[str, Any]] = {}
        self.prefixes: dict[str, str] = {}
        self.keys: dict[str, bytes] = {}

    def signed_as(self, tier: str) -> _Signed:
        """An S3 client that signs with the credential of `tier`."""
        return _Signed(self, tier)

    def admits(self, tier: str, action: str, key: str) -> bool:
        """Whether an Allow of the policy matches and no Deny does, less what this store ignores."""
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
    """The calls of a boto3 S3 client, against a `_VendingStore` and with one credential."""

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
    """Gives credentials with the catalog's real policies and tells the store about them. `unreachable` makes it fail."""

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

    def store_options(self) -> StorageOptions | None:
        raise AssertionError("no table is described or declared here")


@pytest.mark.parametrize(
    ("ignores", "unreachable", "encrypts_with", "adopted", "status", "code", "named"),
    [
        pytest.param("scope", False, None, None, 400, 13, "write_outside_refused, final_manifest_refused, ref_put_refused", id="store-ignores-scope"),
        pytest.param("conditional-put", False, None, None, 400, 13, "conditional_put_refused", id="store-ignores-conditional-put"),
        pytest.param("conditional-put", False, None, {"team": "kept"}, 400, 13, "conditional_put_refused", id="store-of-an-adopted-bucket"),
        pytest.param("conditional-put", False, None, {}, 400, 13, "conditional_put_refused", id="store-of-an-adopted-bucket-with-no-tag"),
        pytest.param("deny", False, None, None, 400, 13, "final_manifest_refused", id="store-ignores-the-write-tiers-deny"),
        pytest.param("allow-list", False, None, None, 400, 13, "ref_put_refused", id="store-reduces-the-policy-to-its-prefix"),
        pytest.param("write-tier", False, None, None, 503, 17, None, id="write-tier-stages-nothing"),
        pytest.param(None, True, None, None, 503, 17, None, id="sts-unreachable"),
        pytest.param(None, False, None, None, 200, None, None, id="store-conforms"),
        pytest.param(
            None,
            False,
            "arn:aws:kms:eu-north-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
            None,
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
    adopted: dict[str, str] | None,
    status: int,
    code: int | None,
    named: str | None,
) -> None:
    """The create tries out the store first. Commits need put-if-absent, and credentials need their policy to be obeyed.

    A store that fails a check is a 400 that names it. A store that could not be asked is a 503, and the caller may retry.
    A refused create removes the bucket it made, whose mark would keep every other warehouse from using it. A bucket
    that was there before (`adopted`, its tags) stays as it was.
    """
    vending = _VendingStore(ignores=ignores)
    monkeypatch.setattr(wh_ep.storage_probe, "s3_client", lambda *a, **k: vending.signed_as(k["key_pair"].access_key_id))
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[get_vendor] = lambda: _ScopedVendor(vending, unreachable=unreachable, encrypts_with=encrypts_with)
    _mk_projects(client, "acme")

    bucket = f"probed-{uuid.uuid4().hex[:8]}"
    store = s3_backends[DEFAULT_ACCOUNT_ID]["aws"]
    if adopted is not None:
        store.create_bucket(bucket, "us-east-1")
        store.put_bucket_tagging(bucket, adopted)

    resp = client.post("/management/v1/warehouses", json={"id": "wh-p", "project": "acme", "bucket": bucket, "adopt_bucket": adopted is not None})

    registered = seeding.read_warehouse(catalog_database.url, "wh-p") is not None
    left = store.tagger.get_tag_dict_for_resource(store.buckets[bucket].arn) if bucket in store.buckets else None
    assert (resp.status_code, registered, left) == (status, status == 200, {wh_svc.BUCKET_MARK: "wh-p"} if status == 200 else adopted), resp.text
    if code is not None:
        assert (resp.headers["content-type"], resp.json()["code"]) == ("application/problem+json", code), resp.text
    if named is not None:
        assert f"({named})" in resp.json()["detail"], resp.text
    assert vending.keys == {}, f"the probe left objects in the warehouse's bucket: {sorted(vending.keys)}"


def test_create_warehouse_cross_project_collision_409(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    # Registered in a second project, the warehouse would open its tables to that project's readers. The first project
    # may send its create again, as it must after one that failed halfway.
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "evil")
    assert client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "acme"}).status_code == 200
    r = client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "evil"})
    assert (r.status_code, r.json()["code"]) == (409, 2), r.text
    assert client.post("/management/v1/warehouses", json={"id": "wh-x", "project": "acme"}).status_code == 200


def test_create_warehouse_bucket_claimed_by_another_warehouse_409(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    # The caller names the bucket. On another project's bucket, their maintenance policy could delete its old versions.
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "evil")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "bucket": "acme-wh"}).status_code == 200
    rival = client.post("/management/v1/warehouses", json={"id": "wh-evil", "project": "evil", "bucket": "acme-wh"})
    same = client.post("/management/v1/warehouses", json={"id": "wh-a2", "project": "acme", "bucket": "acme-wh"})
    assert ((rival.status_code, rival.json()["code"]), (same.status_code, same.json()["code"])) == ((409, 2), (409, 2)), (rival.text, same.text)


def test_create_warehouse_reserved_bucket_refused(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    provisioned: list[str] = []
    monkeypatch.setattr(wh_svc, "provision_bucket", lambda bucket, so, **claim: provisioned.append(bucket))
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url, reserved="lance-source")
    _mk_projects(client, "evil")
    for bucket in ("lance-catalog", "lance-source"):  # the catalog's own root, and one from `LANCE_RESERVED_BUCKETS`
        r = client.post("/management/v1/warehouses", json={"id": "wh-evil", "project": "evil", "bucket": bucket})
        assert r.status_code == 400, r.text
    assert provisioned == []


def test_invalid_id_rejected_400(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme")
    # The id becomes the bucket's name, which takes no capitals and no underscore.
    assert client.post("/management/v1/warehouses", json={"id": "Bad_Name", "project": "acme"}).status_code == 400


def test_recreate_does_not_reactivate_a_deactivated_warehouse(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    # Tools send the same create again and again. Only the activate door may bring a warehouse back.
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")
    created = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})
    assert created.status_code == 200
    created_at = created.json()["created_at"]
    assert client.post("/management/v1/warehouses/wh-a/deactivate").json()["status"] == "deactivated"

    re = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"})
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
    client: TestClient, tmp_path: Any, moto_url: str, armed: bool, declared: dict[str, bool], protected: bool | None
) -> None:
    """A create without `protected` must not be read as `false`, or repeating it would take the protection away."""
    s = _settings(tmp_path, moto_url)
    app_of(client).dependency_overrides[request_settings] = lambda: s
    _mk_projects(client, "acme")
    assert client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme", "protected": armed}).status_code == 200

    answer = client.post("/management/v1/warehouses", json={"id": "wh-a", "project": "acme"} | declared)

    assert (answer.status_code, answer.json().get("protected")) == (200, protected)


def test_a_warehouse_declared_protected_refuses_its_delete(client: TestClient, tmp_path: Any, moto_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The delete also asks for the bucket to be purged. It must be refused before any object is deleted."""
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


def test_a_warehouse_deleted_with_its_bytes_kept_holds_its_bucket_until_it_comes_back_or_its_bytes_go(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    """A plain delete keeps the data in the bucket, so nobody else may take the bucket over and read it.

    Only the same warehouse, in the same project, can come back on it, and the project cannot be deleted. After a delete
    that purges the bucket, its name is free for any project.
    """
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    _mk_projects(client, "acme", "globex")
    assert client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "kept-bkt"}).status_code == 200
    ended = client.delete("/management/v1/warehouses/wh-kept")
    # The store itself is asked, because the catalog would answer the same if the bucket were gone.
    assert (ended.status_code, ended.json()["bucket"], ended.json()["bucket_purged"], ended.json()["objects_purged"]) == (200, "kept-bkt", False, 0), ended.text
    assert "kept-bkt" in s3_backends[DEFAULT_ACCOUNT_ID]["aws"].buckets, "a plain delete removed the bucket"

    gone = client.get("/management/v1/warehouses/wh-kept").status_code
    rival = client.post("/management/v1/warehouses", json={"id": "wh-g1", "project": "globex", "bucket": "kept-bkt"})
    beside = client.post("/management/v1/warehouses", json={"id": "wh-two", "project": "acme", "bucket": "kept-bkt"})
    moved = client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "other-bkt"})
    retired = client.delete("/management/v1/projects/acme")
    back = client.post("/management/v1/warehouses", json={"id": "wh-kept", "project": "acme", "bucket": "kept-bkt"})
    purged = client.delete("/management/v1/warehouses/wh-kept", params={"purge_bucket": "true"})
    # S3 deletes a bucket's tags with the bucket. moto keeps them, and a new bucket of that name would then carry the old
    # warehouse's mark, so the test deletes them.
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
    """A client repeats its delete with the same `Idempotency-Key`. In between, a new warehouse was made under the same id."""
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
    """The warehouse is removed only after its bucket is purged, so it is still there to be deleted again."""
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


def test_deactivate_missing_warehouse_404(client: TestClient, tmp_path: Any, moto_url: str) -> None:
    app_of(client).dependency_overrides[request_settings] = lambda: _settings(tmp_path, moto_url)
    assert client.post("/management/v1/warehouses/ghost/deactivate").status_code == 404
