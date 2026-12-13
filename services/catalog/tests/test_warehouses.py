"""#3-A — warehouse registry, runtime bucket provisioning, and the admin FGA gate (unit).

The registry round-trips against a LOCAL filesystem root (``lakehouse.storage.objectfs.fs_and_base`` falls back to
the local FS for a non-``s3://`` uri), so no object storage is needed here. A warehouse's bucket is created and purged
against moto, which answers a create, a refused create and a delete as S3 does.
The gate is driven through the real ``require_can_create_warehouse`` resolver.
"""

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


# --------------------------------------------------------------------------- #
# registry round-trip
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# the warehouse's bucket: provisioned (an owned bucket is a no-op) and purged
# --------------------------------------------------------------------------- #

_SO = StorageOptions.from_flat({"endpoint": "http://rf:9000", "access_key_id": "k", "secret_access_key": "s", "region": "us-east-1"})
#: The catalog's options against moto, outside us-east-1: where S3 refuses a create naming no LocationConstraint and
#: answers a second create of one's own bucket ``BucketAlreadyOwnedByYou`` (us-east-1 answers that one 200).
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
        # The warehouse's row holds the bucket, so a mark another create left on it (two creates raced to make it) is
        # put right, and a bucket made before marks existed gets one.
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
    """A create racing this one makes the bucket and marks it for its own warehouse between this create's HeadBucket and
    its CreateBucket: the mark is read again before any is written, so the bucket keeps its mark and bytes."""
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
        # Left, it would be a bucket standing unmarked that every later create refuses.
        pytest.param(None, ([], None), id="unmarked-it-is-removed"),
        # A create that took this one's claim over past its lease adopted it meanwhile: the bucket is that create's.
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
    ("held", "removed"),
    [
        pytest.param(["top", "table/data/0.lance", "table/_versions/1.manifest"], 3, id="a-bucket-holding-objects"),
        pytest.param(None, 0, id="a-bucket-already-gone"),
    ],
)
@mock_aws
def test_a_purge_deletes_every_object_and_then_the_bucket_and_counts_the_objects(held: list[str] | None, removed: int) -> None:
    """A re-issued delete, after a purge that finished or that another request finished, finds no bucket and converges."""
    client = boto3.client("s3", region_name="eu-west-1")
    if held is not None:
        client.create_bucket(Bucket="bkt-a", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
    for key in held or []:
        client.put_object(Bucket="bkt-a", Key=key, Body=b"x")

    purged = warehouses.purge_bucket("bkt-a", _WEST, before_each_delete=lambda: None)

    assert (purged, [bucket["Name"] for bucket in client.list_buckets()["Buckets"]]) == (removed, [])


# --------------------------------------------------------------------------- #
# the admin gate — driven through the REAL resolver
# --------------------------------------------------------------------------- #


def test_gate_fails_closed_on_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OpenFGA outage is a 503, never a fall-through: no decision is not a denial."""

    async def outage(_c: object, *, user: str, relation: str, obj: str, **_kw: object) -> bool:
        raise ServiceUnavailableError("openfga down")

    monkeypatch.setattr(fga_reads, "check", outage)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(door_gates.require_can_create_warehouse(AuthzContext(client=MagicMock(), settings=governed_settings(), token=_TOKEN), project="acme"))


_TOKEN = person("alice")


# --------------------------------------------------------------------------- #
# tenant minting (Decision 1) — a tenant is born at POST /management/v1/projects: the estate door
# writes the registry record + the creator's project#admin tuple in ONE operation, and
# warehouse-create keeps a single door (the project's own rung, no bootstrap exception).
# --------------------------------------------------------------------------- #


class _BucketCatalogs:
    """The catalog's connections, answering each warehouse bucket's root with a directory catalog on local disk, so the
    create door gives the warehouse its own row there without reaching a store."""

    def __init__(self, base: Path) -> None:
        self._base = base

    def connection(self, _settings: Settings, *, root: str | None = None, endpoint: str | None = None, plane: str = "metadata") -> LanceNamespace:
        assert root is not None and root.startswith("s3://"), f"the create opened {root!r}, not its bucket"
        return lance_namespace.connect("dir", {"root": str(self._base / root.removeprefix("s3://"))})


def _request(settings: Settings) -> Request:
    """A request carrying the one piece of app state the create touches: the catalog's connections."""
    return request_on(connections=_BucketCatalogs(Path(settings.registry_root.removeprefix("file://"))))


#: The ESTATE ROOT every estate-admin gate (/management/v1/events, /management/v1/access, project creation) checks against,
#: read from the setting: a literal that falls behind `fga_root_object` would seed a grant on an object no gate asks about.
_ROOT_OBJECT = str(Settings.model_fields["fga_root_object"].default)


def _on(store: Any, call: Callable[[OpenFgaClient, Database], Awaitable[Any]]) -> Any:  # noqa: ANN401 — the root conftest's OpenFgaStore and the door's answer
    """Run ``call`` with an OpenFGA client on ``store``, the test's own store on the pinned server, and the catalog's
    database, as the catalog holds them."""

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
    """The guard that REPLACED the bootstrap exception: an unknown project is a 404 (spec code 1,
    problem body) whose detail names the fix — POST /management/v1/projects. Existence comes from the project's row,
    identically for every caller, which is why it runs before authz."""

    async def required(project: str) -> None:
        async with opened_catalog_database() as database:
            await hierarchy.require_project_exists(database, project)

    with pytest.raises(ProjectNotFoundError) as exc:
        asyncio.run(required("ghost"))
    assert "POST /management/v1/projects" in str(exc.value)
    # …and an existing project passes untouched.
    seeding.put_project(catalog_database.url, {"id": "acme", "created_by": "x"})
    asyncio.run(required("acme"))


def test_estate_admin_creates_a_project_and_the_project_then_governs_itself(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, catalog_database: PostgresDatabase
) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """Decision 1 end to end, on the real model: the estate admin mints the TENANT at POST /management/v1/projects (the
    estate door, ``can_create_project`` on the root), its record and her ``project#admin`` tuple in one operation, and every
    warehouse after that passes on the project's OWN rung: with her estate standing withdrawn she still creates them, and a
    member of the project, the rung below its admin, is refused."""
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
    assert minted.admins == ["dex~alice"]  # existence and permission born together, and the response shows it

    openfga_store.delete(estate_admin)
    openfga_store.write(("user:dex~carol", "member", "project:acme"))
    for warehouse_id in ("acme-wh", "acme-two"):
        assert _create_as(settings, "alice", CreateWarehouseRequest(id=warehouse_id, project="acme"), openfga_store).id == warehouse_id
        assert ("user:dex~alice", "owner", f"warehouse:{warehouse_id}") in openfga_store.tuples()
    with pytest.raises(PermissionDeniedError):
        _create_as(settings, "carol", CreateWarehouseRequest(id="acme-carol", project="acme"), openfga_store)
    assert seeding.read_warehouse(catalog_database.url, "acme-carol") is None


def test_a_machine_that_mints_a_project_names_its_person_admin_and_holds_nothing(tmp_path: Any, openfga_store: Any, catalog_database: PostgresDatabase) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
    """LH-433: a machine never becomes a tenant's admin. A provisioning identity (ADR 0143's operator) that
    creates a project must name the person who administers it; it is refused 400 before anything is written
    when it names nobody or a service account's subject, and when it names a person only that person is seeded."""
    from catalog.api.v1.endpoints import projects as proj_ep
    from lakehouse.governed.machine_identity import ServicePrincipal

    provisioner = fga_ids.user_object("kubernetes~system:serviceaccount:ops:provisioner")
    openfga_store.write((provisioner, "admin", _ROOT_OBJECT))
    settings = governed_settings(control_root=_root(tmp_path))
    machine = ServicePrincipal.for_account("system:serviceaccount:ops:provisioner")

    # A service account's subject, the provisioner's own or another release's, is a machine whatever its namespace.
    for unnamed in (None, "kubernetes~system:serviceaccount:rask:rask-sa-web", "kubernetes~system:serviceaccount:ops:provisioner"):
        with pytest.raises(InvalidInputError):
            _create_project_as(settings, machine, proj_ep.CreateProjectRequest(id="acme", admin=unnamed), openfga_store)
        assert seeding.read_project(catalog_database.url, "acme") is None, f"a refused create ({unnamed!r}) wrote the tenant anyway"
    # The admin's issuer is judged after the door's gate: a machine the door refuses is refused alike whichever issuer
    # it names, so it learns nothing of which the deployment names; one the door admits is refused the unnamed issuer.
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
    # Fail-closed at BOTH doors, before ANY side effect: the project door 403s a non-estate-admin, and
    # the warehouse door 404s the unknown tenant (there is no side door left that would mint it). No
    # bucket, no registry record, no tuple either way.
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


# --------------------------------------------------------------------------- #
# reserved buckets: EVERY platform-owned bucket, regardless of zoning
# --------------------------------------------------------------------------- #


def test_reserved_bucket_set_folds_in_the_control_and_multibase_buckets() -> None:
    # The set must cover the shared root, the registry/control bucket and every approved multi-base data
    # bucket, plus the named medallion zone buckets. A warehouse over any of them would hand one project
    # governance of platform (or every tenant's) data there.
    s = catalog_settings(
        root="s3://lance-catalog",
        control_root="s3://lance-control/registry",
        multibase_data_bases="s3://lance-data-1, s3://lance-data-2/prefix",
        reserved_buckets="lance-source",
    )
    assert s.reserved_bucket_set == frozenset({"lance-catalog", "lance-control", "lance-data-1", "lance-data-2", "lance-source"})


def test_reserved_bucket_set_defaults_collapse_to_the_root_bucket() -> None:
    # Defaults: the control root is the catalog root and multibase is off, so nothing extra is reserved,
    # byte-identical to the single-bucket posture. file:// roots contribute no bucket at all.
    s = catalog_settings()
    assert s.reserved_bucket_set == frozenset({"lance-catalog"})
    local = catalog_settings(root="file:///tmp/cat")
    assert local.reserved_bucket_set == frozenset()
