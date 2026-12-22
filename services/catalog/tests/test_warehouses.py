"""A warehouse's bucket, the project it is made in, and the buckets no warehouse may use."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import boto3
import botocore.exceptions
import lance_namespace
import pytest
from fastapi import Request
from lance_namespace import InvalidInputError, LanceNamespace, PermissionDeniedError, ServiceUnavailableError
from moto import mock_aws
from openfga_sdk.client import OpenFgaClient
from unfiled_announcer import unfiled

from catalog.api.authz import door_gates, hierarchy
from catalog.api.authz.context import AuthzContext
from catalog.api.security import Caller
from catalog.core.config import Settings
from catalog.core.not_found import ProjectNotFoundError
from catalog.core.vending import ModeBVendor
from catalog.services import warehouses
from lakehouse.database import Database
from lakehouse.governed import fga_ids, fga_provision, fga_reads
from lakehouse.storage import stored_objects
from lakehouse.storage.errors import StoreRefusedError
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import request_on
from tests.callers import person
from tests.catalog_database_lifespan import opened_catalog_database
from tests.catalog_settings import catalog_settings, governed_settings
from tests.postgres_server import PostgresDatabase


def _root(tmp_path: Any) -> str:
    return f"file://{tmp_path}"


#: Outside us-east-1 S3 refuses a create that names no `LocationConstraint`, and answers a second create of one's own
#: bucket `BucketAlreadyOwnedByYou`. us-east-1 answers that one 200.
_WEST = StorageOptions.from_flat({"access_key_id": "k", "secret_access_key": "s", "region": "eu-west-1"})


@mock_aws
def test_provisioning_creates_the_bucket_in_the_stores_region_under_its_warehouses_mark() -> None:
    warehouses.provision_bucket("bkt-a", _WEST, warehouse_id="wh-a", claim=warehouses.BucketClaim.MARKED)

    client = boto3.client("s3", region_name="eu-west-1")
    assert client.get_bucket_location(Bucket="bkt-a")["LocationConstraint"] == "eu-west-1"
    assert client.get_bucket_tagging(Bucket="bkt-a")["TagSet"] == [{"Key": warehouses.BUCKET_MARK, "Value": "wh-a"}]


@pytest.mark.parametrize(
    ("found", "claim"),
    [
        # A retry of a create finds the bucket under the mark it wrote.
        pytest.param("wh-a", warehouses.BucketClaim.MARKED, id="its-own-mark"),
        # The warehouse's row holds the bucket, so a wrong mark, left by a create that raced this one, is corrected and a
        # missing mark is written.
        pytest.param("wh-other", warehouses.BucketClaim.HELD, id="held-by-its-row-under-another-mark"),
        pytest.param(None, warehouses.BucketClaim.HELD, id="held-by-its-row-unmarked"),
    ],
)
@mock_aws
def test_provisioning_a_bucket_its_warehouse_holds_keeps_its_bytes_and_leaves_its_mark(found: str | None, claim: warehouses.BucketClaim) -> None:
    client = boto3.client("s3", region_name="eu-west-1")
    client.create_bucket(Bucket="bkt-a", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
    client.put_bucket_tagging(Bucket="bkt-a", Tagging={"TagSet": [{"Key": "team", "Value": "kept"}]})
    if found is not None:
        client.put_bucket_tagging(Bucket="bkt-a", Tagging={"TagSet": [{"Key": "team", "Value": "kept"}, {"Key": warehouses.BUCKET_MARK, "Value": found}]})
    client.put_object(Bucket="bkt-a", Key="kept", Body=b"x")

    warehouses.provision_bucket("bkt-a", _WEST, warehouse_id="wh-a", claim=claim)

    assert [held["Key"] for held in client.list_objects_v2(Bucket="bkt-a")["Contents"]] == ["kept"]
    assert {tag["Key"]: tag["Value"] for tag in client.get_bucket_tagging(Bucket="bkt-a")["TagSet"]} == {"team": "kept", warehouses.BUCKET_MARK: "wh-a"}


@pytest.mark.parametrize(
    "region",
    [
        # S3 answers a create of a bucket that exists `BucketAlreadyOwnedByYou` here.
        pytest.param("eu-west-1", id="a-store-that-says-it-exists"),
        # And 200 here, as RustFS answers every create of a bucket that exists.
        pytest.param("us-east-1", id="a-store-that-answers-success"),
    ],
)
@mock_aws
def test_a_bucket_another_create_made_and_marked_after_the_read_is_refused_and_left_as_it_stands(region: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other create runs between this one's HeadBucket and its CreateBucket, so the mark is read again before one is
    written.
    """
    options = StorageOptions.from_flat({"access_key_id": "k", "secret_access_key": "s", "region": region})
    warehouses.provision_bucket("bkt-a", options, warehouse_id="wh-other", claim=warehouses.BucketClaim.MARKED)
    client = boto3.client("s3", region_name=region)
    client.put_object(Bucket="bkt-a", Key="theirs", Body=b"x")
    raced = boto3.client("s3", region_name=region)
    absent = botocore.exceptions.ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")
    monkeypatch.setattr(raced, "head_bucket", MagicMock(side_effect=absent))
    monkeypatch.setattr(warehouses, "object_client", lambda options: raced)

    with pytest.raises(lance_namespace.NamespaceAlreadyExistsError):
        warehouses.provision_bucket("bkt-a", options, warehouse_id="wh-a", claim=warehouses.BucketClaim.MARKED)

    assert client.get_bucket_tagging(Bucket="bkt-a")["TagSet"] == [{"Key": warehouses.BUCKET_MARK, "Value": "wh-other"}]
    assert [held["Key"] for held in client.list_objects_v2(Bucket="bkt-a")["Contents"]] == ["theirs"]


@pytest.mark.parametrize(
    ("marked_meanwhile", "left"),
    [
        # Left there without a mark, the bucket would be refused by every later create.
        pytest.param(None, ([], None), id="unmarked-it-is-removed"),
        # Meanwhile another create took over this one's expired claim, so the bucket is that create's.
        pytest.param("wh-a", (["bkt-a"], "wh-a"), id="marked-meanwhile-it-is-left"),
    ],
)
@mock_aws
def test_a_bucket_whose_mark_the_store_refuses_is_removed_only_while_no_create_has_marked_it(
    marked_meanwhile: str | None, left: tuple[list[str], str | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = boto3.client("s3", region_name="eu-west-1")

    def refused(_client: Any, bucket: str, _tags: Any) -> None:  # noqa: ANN401 — boto3's client is typed by stubs this suite does not install
        if marked_meanwhile is not None:
            client.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [{"Key": warehouses.BUCKET_MARK, "Value": marked_meanwhile}]})
        raise StoreRefusedError("the store refused the bucket's tags")

    monkeypatch.setattr(warehouses, "_mark", refused)

    with pytest.raises(StoreRefusedError):
        warehouses.provision_bucket("bkt-a", _WEST, warehouse_id="wh-a", claim=warehouses.BucketClaim.MARKED)

    standing = [held["Name"] for held in client.list_buckets()["Buckets"]]
    mark = {tag["Key"]: tag["Value"] for tag in client.get_bucket_tagging(Bucket="bkt-a")["TagSet"]}.get(warehouses.BUCKET_MARK) if standing else None
    assert (standing, mark) == left


@mock_aws
def test_a_create_the_store_refuses_is_the_stores_refusal() -> None:
    """S3 refuses a bucket name of fewer than three characters, which the warehouse door never sends."""
    with pytest.raises(StoreRefusedError):
        warehouses.provision_bucket("b", _WEST, warehouse_id="wh-b", claim=warehouses.BucketClaim.MARKED)


@pytest.mark.parametrize(
    ("held", "versioned", "removed"),
    [
        pytest.param(["top", "table/data/0.lance", "table/_versions/1.manifest"], False, 3, id="a-bucket-holding-objects"),
        # A platform store keeps versions, and S3 deletes no bucket holding one, nor one holding a delete marker.
        pytest.param(["top", "table/data/0.lance", "table/_versions/1.manifest"], True, 6, id="a-bucket-holding-versions-and-delete-markers"),
        pytest.param(None, False, 0, id="a-bucket-already-gone"),
    ],
)
@mock_aws
def test_a_purge_deletes_every_object_and_then_the_bucket_and_counts_the_objects(
    held: list[str] | None, versioned: bool, removed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge sent again finds no bucket and succeeds. It deletes two entries per request here, so it must read on."""
    monkeypatch.setattr(stored_objects, "DELETE_BATCH", 2)
    client = boto3.client("s3", region_name="eu-west-1")
    if held is not None:
        client.create_bucket(Bucket="bkt-a", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
    if versioned:
        client.put_bucket_versioning(Bucket="bkt-a", VersioningConfiguration={"Status": "Enabled"})
    for key in held or []:
        client.put_object(Bucket="bkt-a", Key=key, Body=b"x")
        if versioned:
            client.delete_object(Bucket="bkt-a", Key=key)
            client.put_object(Bucket="bkt-a", Key=key, Body=b"put again")

    purged = warehouses.purge_bucket("bkt-a", _WEST, before_each_delete=lambda: None)

    assert (purged, [bucket["Name"] for bucket in client.list_buckets()["Buckets"]]) == (removed, [])


def test_gate_fails_closed_on_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """When OpenFGA is away nobody has decided, so the answer is 503 and neither admits nor denies."""

    async def outage(_c: object, *, user: str, relation: str, obj: str, **_kw: object) -> bool:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(fga_reads, "check", outage)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(door_gates.require_can_create_warehouse(AuthzContext(client=MagicMock(), settings=governed_settings(), token=_TOKEN), project="acme"))


_TOKEN = person("alice")


class _BucketCatalogs:
    """The catalog's connections, answering each warehouse's root with a namespace on local disk."""

    def __init__(self, base: Path) -> None:
        self._base = base

    def connection(
        self, _settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: str = "metadata", renewed: bool = False
    ) -> LanceNamespace:
        assert root is not None and root.startswith("s3://"), f"the create opened {root!r}, not its bucket"
        return lance_namespace.connect("dir", {"root": str(self._base / root.removeprefix("s3://"))})


def _request(settings: Settings) -> Request:
    """A request with the one piece of app state the create reads."""
    return request_on(connections=_BucketCatalogs(Path(settings.registry_root.removeprefix("file://"))))


#: The estate, on which every estate-admin door asks. Read from `Settings`, so that a grant seeded here is one they see.
_ROOT_OBJECT = Settings.fga_root_object


def _on(store: Any, call: Callable[[OpenFgaClient, Database], Awaitable[Any]]) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore and the door's answer
    """Run `call` with an OpenFGA client on `store` and the catalog's database."""

    async def _run() -> Any:  # noqa: ANN401 — the door's answer
        async with fga_provision.make_client(store.url, store.store_id, store.model_id, token_file=None) as client, opened_catalog_database() as database:
            return await call(client, database)

    return asyncio.run(_run())


def _create_as(settings: Settings, name: str, body: Any, store: Any) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore
    from catalog.api.v1.endpoints import warehouses as wh_ep
    from catalog.services.owed_control import NoControl

    return _on(
        store,
        lambda client, database: wh_ep.create_warehouse(
            context=AuthzContext(client=client, settings=settings, token=person(name)),
            database=database,
            request=_request(settings),
            control=NoControl(),
            vendor=ModeBVendor(),  # the default `get_vendor` falls back to: no direct credentials, so the probe skips
            body=body,
        ),
    )


def _create_project_as(settings: Settings, token: Caller, body: Any, store: Any) -> Any:  # noqa: ANN401 — the request body and the root conftest's OpenFgaStore
    from catalog.api.v1.endpoints import projects as proj_ep
    from catalog.services.owed_control import NoControl

    return _on(
        store,
        lambda client, database: proj_ep.create_project(
            context=AuthzContext(client=client, settings=settings, token=token), database=database, announcer=unfiled(NoControl()), body=body
        ),
    )


def test_require_project_exists_refuses_an_unknown_tenant(catalog_database: PostgresDatabase) -> None:
    """The refusal names the door that makes a project. It is the same for every caller, so it comes before authorization."""

    async def required(project: str) -> None:
        async with opened_catalog_database() as database:
            await hierarchy.require_project_exists(database, project)

    with pytest.raises(ProjectNotFoundError) as exc:
        asyncio.run(required("ghost"))
    assert "POST /management/v1/projects" in str(exc.value)
    seeding.put_project(catalog_database.url, {"id": "acme", "created_by": "x"})
    asyncio.run(required("acme"))


def test_estate_admin_creates_a_project_and_the_project_then_governs_itself(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, catalog_database: PostgresDatabase
) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """alice's estate grant is withdrawn once the project is made. She still creates warehouses in it as its admin, and a
    member of the project may not.
    """
    from catalog.api.v1.endpoints import projects as proj_ep
    from catalog.schemas import CreateWarehouseRequest

    estate_admin = ("user:dex~alice", "admin", _ROOT_OBJECT)
    openfga_store.write(estate_admin, ("user:dex~bob", "owner", _ROOT_OBJECT))
    monkeypatch.setattr(warehouses, "provision_bucket", lambda bucket, so, **claim: None)
    settings = governed_settings(control_root=_root(tmp_path))

    with pytest.raises(PermissionDeniedError):
        _create_project_as(settings, person("bob"), proj_ep.CreateProjectRequest(id="acme"), openfga_store)
    minted = _create_project_as(settings, person("alice"), proj_ep.CreateProjectRequest(id="acme"), openfga_store)
    assert ("user:dex~alice", "admin", "project:acme") in openfga_store.tuples()
    assert minted.admins == ["dex~alice"]
    openfga_store.delete(estate_admin)
    openfga_store.write(("user:dex~carol", "member", "project:acme"))
    for warehouse_id in ("acme-wh", "acme-two"):
        assert _create_as(settings, "alice", CreateWarehouseRequest(id=warehouse_id, project="acme"), openfga_store).id == warehouse_id
        assert ("user:dex~alice", "owner", f"warehouse:{warehouse_id}") in openfga_store.tuples()
    with pytest.raises(PermissionDeniedError):
        _create_as(settings, "carol", CreateWarehouseRequest(id="acme-carol", project="acme"), openfga_store)
    assert seeding.read_warehouse(catalog_database.url, "acme-carol") is None


def test_a_machine_that_mints_a_project_names_its_person_admin_and_holds_nothing(tmp_path: Any, openfga_store: Any, catalog_database: PostgresDatabase) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """A machine never administers a project. One that names nobody, or another machine, is refused before anything is
    written.
    """
    from catalog.api.v1.endpoints import projects as proj_ep
    from lakehouse.governed.machine_identity import ServicePrincipal

    provisioner = fga_ids.user_object("kubernetes~system:serviceaccount:ops:provisioner")
    openfga_store.write((provisioner, "admin", _ROOT_OBJECT))
    settings = governed_settings(control_root=_root(tmp_path))
    machine = ServicePrincipal.for_account("system:serviceaccount:ops:provisioner")

    # A service account is a machine whichever Kubernetes namespace it is in.
    for unnamed in (None, "kubernetes~system:serviceaccount:rask:rask-sa-web", "kubernetes~system:serviceaccount:ops:provisioner"):
        with pytest.raises(InvalidInputError):
            _create_project_as(settings, machine, proj_ep.CreateProjectRequest(id="acme", admin=unnamed), openfga_store)
        assert seeding.read_project(catalog_database.url, "acme") is None, f"a refused create ({unnamed!r}) wrote the tenant anyway"
    # The admin's issuer is judged only after the caller is authorized, so a caller the door refuses does not learn which
    # issuers the deployment knows.
    stranger = ServicePrincipal.for_account("system:serviceaccount:ops:stranger")
    with pytest.raises(PermissionDeniedError):
        _create_project_as(settings, stranger, proj_ep.CreateProjectRequest(id="acme", admin="okta~alice"), openfga_store)
    with pytest.raises(InvalidInputError, match="the idp id 'okta'"):
        _create_project_as(settings, machine, proj_ep.CreateProjectRequest(id="acme", admin="okta~alice"), openfga_store)

    minted = _create_project_as(settings, machine, proj_ep.CreateProjectRequest(id="acme", admin="dex~alice"), openfga_store)

    assert minted.admins == ["dex~alice"]
    assert {t for t in openfga_store.tuples() if t[2] == "project:acme"} == {("user:dex~alice", "admin", "project:acme")}, (
        "the machine holds a tuple on the tenant it minted"
    )


def test_an_ordinary_user_cannot_mint_a_tenant_through_any_door(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, catalog_database: PostgresDatabase
) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    from catalog.api.v1.endpoints import projects as proj_ep
    from catalog.schemas import CreateWarehouseRequest

    openfga_store.write(("user:dex~alice", "admin", _ROOT_OBJECT))
    provisioned: list[str] = []
    monkeypatch.setattr(warehouses, "provision_bucket", lambda bucket, so, **claim: provisioned.append(bucket))
    settings = governed_settings(control_root=_root(tmp_path))

    with pytest.raises(PermissionDeniedError):
        _create_project_as(settings, person("mallory"), proj_ep.CreateProjectRequest(id="evil"), openfga_store)
    with pytest.raises(ProjectNotFoundError):
        _create_as(settings, "mallory", CreateWarehouseRequest(id="evil-wh", project="evil"), openfga_store)
    assert provisioned == []
    assert (seeding.read_project(catalog_database.url, "evil"), seeding.read_warehouse(catalog_database.url, "evil-wh")) == (None, None)
    assert openfga_store.tuples() == {("user:dex~alice", "admin", _ROOT_OBJECT)}


def test_reserved_bucket_set_folds_in_the_control_and_multibase_buckets() -> None:
    # A warehouse on any of these buckets would give one project's admins the platform's, or every tenant's, data there.
    s = catalog_settings(
        root="s3://lance-catalog",
        control_root="s3://lance-control/registry",
        multibase_data_bases="s3://lance-data-1, s3://lance-data-2/prefix",
        reserved_buckets="lance-source",
    )
    assert s.reserved_bucket_set == frozenset({"lance-catalog", "lance-control", "lance-data-1", "lance-data-2", "lance-source"})


def test_reserved_bucket_set_defaults_collapse_to_the_root_bucket() -> None:
    # By default the control root is the catalog's root and there are no data bases. A `file://` root has no bucket.
    s = catalog_settings()
    assert s.reserved_bucket_set == frozenset({"lance-catalog"})
    local = catalog_settings(root="file:///tmp/cat")
    assert local.reserved_bucket_set == frozenset()
