"""Deleting a warehouse with everything in it removes each object first and its grants after.

Were the grants to go first, a failure would leave data in place that nobody can reach. When something fails part-way,
sending the same delete again finishes it.
"""

import json
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from types import ModuleType
from typing import Any

import boto3
import httpx2
import lance
import psycopg
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from lance_namespace import ConcurrentModificationError, LanceNamespace, NamespaceNotEmptyError, TableNotFoundError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientWriteRequest

from catalog.api import events_relay, owed_steps
from catalog.api.dependencies import get_control_emitter
from catalog.api.owed_steps import OwedStepsTick
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import get_settings
from catalog.core.namespace import NamespaceConnections
from catalog.services import clone_ending_records, request_lease, table_claims, warehouse_removal, warehouses
from catalog.services.owed_lineage import BusEmitter, LineageWiring
from catalog.services.owed_publisher import OwedPublisher
from catalog.services.request_lease import LEASE
from catalog.services.tables import rename
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.events.lineage_events import dataset_uuids
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from lakehouse.records import base_registry, clone_sources, data_directories
from lakehouse.records.trash import TrashKind
from lakehouse.storage.client import S3Client
from lakehouse.storage.options import StorageOptions
from services.catalog.tests.announcement_filings import age_filings
from tests import seeding
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.catalog_sessions import until_waiting_on_a_lock
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, GovernedCatalog, StoreTuples
from tests.integration.openfga_grants import principal_key
from tests.postgres_server import PostgresDatabase
from tests.store_answers import answered


PROJECT = "acme"
WAREHOUSE = "acme-wh"


class _Outage:
    """The catalog's OpenFGA client, which refuses the revokes of `down` after the first `spared`.

    Every other call reaches the real store, which `tuples` reads.
    """

    def __init__(self, client: OpenFgaClient, store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
        self._held = StoreTuples(store)
        self._client = client
        self.down: str | None = None
        self.spared = 0

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 — every other call is the real client's
        return getattr(self._client, name)

    @property
    def real(self) -> OpenFgaClient:
        """The client that no outage stands in front of."""
        return self._client

    @property
    def tuples(self) -> set[tuple[str, str, str]]:
        return self._held.tuples

    def naming(self, objects: list[str]) -> dict[str, set[tuple[str, str, str]]]:
        return self._held.naming(objects)

    def stop_after_one(self, obj: str) -> None:
        """Refuse every revoke that names `obj` after the first."""
        self.down, self.spared = obj, 1

    async def write(self, body: ClientWriteRequest, options: dict[str, Any] | None = None) -> Any:  # noqa: ANN401 — the SDK's own answer
        if self.down is not None and any(self.down in (t.user, t.object) for t in body.deletes or []):
            if self.spared == 0:
                raise OSError("openfga did not answer")
            self.spared -= 1
        return await self._client.write(body, options)


class _Tenant:
    """Project `acme` with a warehouse on a bucket of its own, driven by the project's admin."""

    def __init__(  # noqa: PLR0913 — the catalog's collaborators this tenant drives and reads
        self,
        client: TestClient,
        store: _Outage,
        bus: BusDouble,
        s3: S3Client,
        bucket: str,
        monkeypatch: pytest.MonkeyPatch,
        *,
        database: PostgresDatabase,
        dex: Any,  # noqa: ANN401 — the root conftest's DexIssuer
    ) -> None:
        self.client = client
        self._dex = dex
        self.database = database
        self.store = store
        self.bus = bus
        self.s3 = s3
        self.warehouse = WAREHOUSE
        self.bucket = bucket
        self.monkeypatch = monkeypatch
        #: The uuid each table's policy is kept under, as the policy door answered it.
        self.policy_uuids: dict[str, str] = {}
        #: The OpenFGA object of each `<kind>:<name>` this tenant made. A warehouse goes by its id, a table or namespace
        #: by its uuid.
        self.objects: dict[str, str] = {f"warehouse:{WAREHOUSE}": f"warehouse:{WAREHOUSE}"}

    def _minted(self, kind: str, name: str) -> None:
        answer = self.client.post(f"/v1/{kind}/{name}/describe", json={})
        assert answer.status_code == 200, answer.text
        self.objects[f"{kind}:{name}"] = f"{kind}:{answer.json()['properties'][UUID_PROPERTY]}"

    def fga(self, named: list[str]) -> list[str]:
        """The OpenFGA objects of `named`, each a `<kind>:<name>`."""
        return [self.objects[name] for name in named]

    def create_namespace(self, namespace: str) -> None:
        answer = self.client.post(f"/v1/namespace/{namespace}/create", json={})
        assert answer.status_code == 200, answer.text
        self._minted("namespace", namespace)

    def create_table(self, table: str) -> None:
        answer = self.client.post(f"/v1/table/{table}/create", content=ROWS, headers={"Content-Type": ARROW_STREAM_MEDIA_TYPE})
        assert answer.status_code == 200, answer.text
        self._minted("table", table)

    def drop(self, kind: str, name: str, body: dict[str, str] | None = None) -> None:
        answer = self.client.post(f"/v1/{kind}/{name}/drop", json=body or {})
        assert answer.status_code == 200, answer.text

    def set_policy(self, table: str) -> None:
        answer = self.client.post(f"/management/v1/table/{table}/policy/set", json={"retention_days": 7})
        assert answer.status_code == 200, answer.text
        self.policy_uuids[table] = str(answer.json()["uuid"])

    def delete_warehouse(self) -> httpx2.Response:
        return self.client.delete(f"/management/v1/warehouses/{self.warehouse}", params={"cascade": "true", "purge_bucket": "true"})

    def trashed(self, objects: list[tuple[TrashKind, str]]) -> list[tuple[TrashKind, str]]:
        """Those of `objects` that are still in the trash under that name."""
        held = {(row["kind"], row["dropped_as"]) for row in seeding.trashed(self.database.url)}
        return [each for each in objects if each in held]

    def trash_locations(self, tables: list[str]) -> list[str]:
        """Where the trash says the bytes of each of `tables` are."""
        held = [row for row in seeding.trashed(self.database.url) if row["kind"] == "table"]
        return [row["location"] for table in tables for row in held if row["dropped_as"] == table]

    def base_recorded(self, locations: list[str]) -> list[str]:
        """Those of `locations` the catalog's database still keeps a base record for."""
        return [location for location in locations if base_registry.read_base_record(app_of(self.client).state.database, location) is not None]

    def has_policy(self, table: str) -> bool:
        """Whether the policy `set_policy` gave `table` still stands."""
        return seeding.read_policy(self.database.url, "table", self.policy_uuids[table]) is not None

    def present(self, objects: list[str]) -> list[str]:
        """Those of `objects` the catalog still serves."""
        served: list[str] = []
        for obj in objects:
            kind, _, name = obj.partition(":")
            answer = self.client.get(f"/management/v1/warehouses/{name}") if kind == "warehouse" else self.client.post(f"/v1/{kind}/{name}/exists", json={})
            # alice owns everything in the warehouse, so a 403 also means the name is gone. The catalog answers 404 only
            # where the parent namespace still exists and she may read it.
            absent = (404,) if kind == "warehouse" else (404, 403)
            assert answer.status_code in (200, *absent), f"{obj}: {answer.status_code} {answer.text}"
            if answer.status_code == 200:
                served.append(obj)
        return served

    def bearer(self, person: str) -> dict[str, str]:
        """The headers of a request signed in as `person`."""
        return {"Authorization": f"Bearer {self._dex.mint(person, connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"}

    def sees_the_warehouse(self, person: str) -> bool:
        """Whether `person` may describe the warehouse."""
        answer = self.client.post(f"/v1/namespace/{self.warehouse}/describe", json={}, headers=self.bearer(person))
        assert answer.status_code in {200, 403, 404}, answer.text
        return answer.status_code == 200

    def announced_drops(self) -> list[str]:
        """The tables announced as dropped, in order."""
        return [str(event["dataset"]["name"]) for event in self.bus.events if _lifecycle(event) == "DROP"]

    def announced_drop_uuids(self) -> list[str]:
        """The uuid of each table announced as dropped, sorted."""
        return sorted(str(dataset_uuids(event["dataset"]).table_uuid) for event in self.bus.events if _lifecycle(event) == "DROP")

    def bucket_exists(self) -> bool:
        try:
            self.s3.head_bucket(Bucket=self.bucket)
        except ClientError:
            return False
        return True


def _lifecycle(event: dict[str, Any]) -> str | None:
    facets = event["dataset"]["facets"] if "dataset" in event else {}
    return facets.get("lifecycleStateChange", {}).get("lifecycleStateChange")


@pytest.fixture
def tenant(moto_url: str, monkeypatch: pytest.MonkeyPatch, openfga_store: Any, dex_issuer: Any, catalog_database: PostgresDatabase) -> Iterator[_Tenant]:  # noqa: ANN401 — the root conftest's fixtures
    """A tenant on a catalog of its own, with alice the estate's admin and so the owner of all it holds."""
    control = f"control-{uuid.uuid4().hex[:10]}"
    bucket = f"{control}-wh"
    s3: S3Client = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    s3.create_bucket(Bucket=control)
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": f"s3://{control}",
        "LANCE_CONTROL_ROOT": f"s3://{control}",
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_CONTROL_EMIT_ENABLED": "false",
        "LANCE_TRASH_GRACE_DAYS": "7",
        "RASK_OIDC_ENABLED": "true",
        "RASK_OIDC_ISSUER": dex_issuer.issuer,
        "RASK_OIDC_AUDIENCE": "lance-catalog",
        "RASK_OIDC_ALLOW_INSECURE": "true",
        "RASK_OIDC_IDP_ID": GovernedCatalog.IDP,
        "RASK_OIDC_CONNECTORS": json.dumps({GovernedCatalog.CONNECTOR: GovernedCatalog.IDP}),
        "RASK_FGA_ENABLED": "true",
        "RASK_FGA_API_URL": openfga_store.url,
        "RASK_FGA_STORE_ID": openfga_store.store_id,
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    from catalog.main import app

    bus = BusDouble()
    # The doors that finish a clone's ending ask for the reclaimer.
    alice = f"user:{GovernedCatalog.IDP}~alice"
    openfga_store.write((alice, "admin", "estate:rask"), (alice, "reclaimer", "estate:rask"))
    bearer = {"Authorization": f"Bearer {dex_issuer.mint('alice', connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"}

    with TestClient(app, headers=bearer) as client:
        store = _Outage(app.state.fga, openfga_store)
        monkeypatch.setattr(app.state, "fga", store)
        # The emitter writes each event as a row in the catalog's database before it publishes it.
        publisher = OwedPublisher(bus, app.state.database, timeout_seconds=5.0, lineage_topic="lineage.events.v1")
        emitter = BusEmitter(publisher, LineageWiring(job_namespace="lance-catalog", dataset_namespace="lance-namespace://localhost/api/catalog"))
        monkeypatch.setattr(app.state, "lineage_emitter", emitter, raising=False)
        monkeypatch.setattr(app.state, "owed_publisher", publisher)
        for path, body in (
            ("/management/v1/projects", {"id": PROJECT}),
            ("/management/v1/warehouses", {"id": WAREHOUSE, "project": PROJECT, "bucket": bucket}),
        ):
            answer = client.post(path, json=body)
            assert answer.status_code == 200, f"{path}: {answer.text}"
        yield _Tenant(client, store, bus, s3, bucket, monkeypatch, database=catalog_database, dex=dex_issuer)
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def test_a_cascade_removes_every_table_and_namespace_then_revokes_their_grants(tenant: _Tenant, moto_url: str) -> None:
    """The trash of the warehouse goes too, with the grants, policies and records an undrop would have needed.

    A table listed in the store that the catalog has no row for is removed as well: there is nothing else to end for it.
    The bucket was lost and made again before, so `raw$a` names two tables: a lost one, and the one the bucket lists.
    """
    tenant.create_namespace("acme-wh$raw")
    for table in ("acme-wh$raw$a", "acme-wh$raw$old"):
        tenant.create_table(table)
    lost = tenant.fga(["table:acme-wh$raw$a", "table:acme-wh$raw$old"])
    _lose_the_bucket(tenant)
    # A connection from before the loss fails on every read until it is too old to serve.
    tenant.monkeypatch.setattr(app_of(tenant.client).state, "connections", NamespaceConnections())
    for warehouse, bucket in ((tenant.warehouse, tenant.bucket), ("other-wh", f"{tenant.bucket}-other")):
        posted = tenant.client.post("/management/v1/warehouses", json={"id": warehouse, "project": PROJECT, "bucket": bucket})
        assert posted.status_code == 200, posted.text
    tenant.create_namespace("acme-wh$raw")
    for table in ("acme-wh$raw$a", "acme-wh$raw$b", "acme-wh$raw$unidentified"):
        tenant.create_table(table)
    unidentified_at = str(tenant.client.post("/v1/table/acme-wh$raw$unidentified/describe", json={}).json()["location"])
    seeding.end_trash(tenant.database.url, tenant.objects["table:acme-wh$raw$unidentified"].partition(":")[2])
    tenant.create_namespace("acme-wh$raw$inner")
    tenant.create_table("acme-wh$raw$inner$c")
    tenant.create_table("acme-wh$raw$trashed")
    tenant.drop("table", "acme-wh$raw$trashed")
    tenant.create_namespace("acme-wh$cleaned")
    tenant.create_table("acme-wh$cleaned$s")
    tenant.set_policy("acme-wh$cleaned$s")
    tenant.drop("namespace", "acme-wh$cleaned", {"behavior": "Cascade"})
    tenant.create_namespace("acme-wh$served")
    tenant.create_table("acme-wh$served$g")
    tenant.drop("table", "acme-wh$served$g")
    tenant.drop("namespace", "acme-wh$served")
    trash_held: list[tuple[TrashKind, str]] = [
        ("table", "acme-wh$raw$trashed"),
        ("table", "acme-wh$cleaned$s"),
        ("namespace", "acme-wh$cleaned"),
        ("table", "acme-wh$served$g"),
    ]
    tables = ["acme-wh$raw$a", "acme-wh$raw$b", "acme-wh$raw$inner$c", "acme-wh$raw$trashed", "acme-wh$cleaned$s", "acme-wh$served$g"]
    governed = [
        f"warehouse:{tenant.warehouse}",
        "namespace:acme-wh$raw",
        "namespace:acme-wh$raw$inner",
        "namespace:acme-wh$cleaned",
        *(f"table:{table}" for table in tables),
    ]
    assert len(tenant.store.naming(tenant.fga(governed))) == len(governed), "an object was seeded no tuple, so the revoke below would pass vacuously"
    assert tenant.trashed(trash_held) == trash_held and tenant.has_policy("acme-wh$cleaned$s"), "nothing kept for an undrop, so its end would pass vacuously"
    locations = tenant.trash_locations(["acme-wh$raw$trashed", "acme-wh$cleaned$s", "acme-wh$served$g"])
    assert len(tenant.base_recorded(locations)) == 3, "a trashed table kept no base record, so its end would pass vacuously"
    detached = {
        table: str(tenant.client.post(f"/v1/table/{table}/describe", json={}).json()["location"])
        for table in ("acme-wh$raw$a", "acme-wh$raw$b", "acme-wh$raw$inner$c")
    }
    assert tenant.base_recorded([unidentified_at]) == [unidentified_at], "the unidentified table kept no base record, so its end would pass vacuously"
    key = {"aws_endpoint": moto_url, "aws_access_key_id": "test", "aws_secret_access_key": "test", "aws_region": "us-east-1", "aws_allow_http": "true"}
    source = lance.dataset(detached["acme-wh$raw$a"], storage_options=key)
    source.shallow_clone(f"s3://{tenant.bucket}-other/clone", source.version, storage_options=key)
    tenant.create_namespace("other-wh$n")
    assert tenant.client.post("/v1/table/other-wh$n$clone/register", json={"location": "clone"}).status_code == 200
    read_outside = tenant.delete_warehouse()
    assert (read_outside.status_code, read_outside.json().get("code")) == (409, 19), read_outside.text
    assert tenant.client.post("/v1/table/other-wh$n$clone/deregister", json={}).status_code == 200
    held = len(tenant.store.tuples)
    tenant.bus.sent.clear()
    control = ControlEmitterDouble()
    app_of(tenant.client).dependency_overrides[get_control_emitter] = lambda: control

    answer = tenant.delete_warehouse()

    assert answer.status_code == 200, answer.text
    assert {table: seeding.table_at(tenant.database.url, location) for table, location in detached.items()} == dict.fromkeys(detached), (
        "a detached table's location stayed held"
    )
    body = answer.json()
    assert (body["namespaces_dropped"], body["bucket_purged"]) == (["acme-wh$raw$inner", "acme-wh$raw"], True)
    assert tenant.store.naming(tenant.fga(governed)) == {}, "a grant outlived the object it was on"
    assert (tenant.trashed(trash_held), tenant.has_policy("acme-wh$cleaned$s")) == ([], False), "the warehouse's trash outlived it"
    assert tenant.base_recorded(locations) == [], "a trashed table's base record outlived its warehouse"
    assert body["tuples_revoked"] == held - len(tenant.store.tuples), "the door reported a count the store did not lose"
    ended = [*lost, *tenant.fga([f"table:{table}" for table in detached])]
    assert tenant.announced_drop_uuids() == sorted(obj.removeprefix("table:") for obj in ended), "a table's end was not told once"
    assert not tenant.bucket_exists()
    # The table without a row is announced by its name, and its base record goes when the bucket is purged.
    assert "acme-wh$raw$unidentified" in body["tables_removed"]
    assert [(event.object_id, event.object_name) for event in control.events if event.action == "table_deregistered"] == [
        ("table:acme-wh$raw$unidentified", "acme-wh$raw$unidentified")
    ]
    assert tenant.base_recorded([unidentified_at]) == [], "the unidentified table's base record outlived the purge of its bytes"


def _the_backend_does_not_answer_one_detach(tenant: _Tenant) -> None:
    real_call = native.call
    pending = [True]

    def _call(ns: LanceNamespace, operation: str, *args: object) -> object:
        if operation == "deregister_table" and pending:
            pending.clear()
            raise OSError("the namespace backend did not answer")
        return real_call(ns, operation, *args)

    tenant.monkeypatch.setattr(native, "call", _call)


@pytest.mark.parametrize(
    "fail",
    [
        pytest.param(lambda tenant: tenant.store.stop_after_one(tenant.objects["table:acme-wh$raw$b"]), id="openfga-stops-in-a-namespace-of-the-warehouse"),
        pytest.param(lambda tenant: tenant.store.stop_after_one(tenant.objects["table:acme-wh$raw$inner$d"]), id="openfga-stops-in-its-trash"),
        pytest.param(_the_backend_does_not_answer_one_detach, id="the-backend-does-not-answer-one-detach"),
        pytest.param(
            lambda tenant: tenant.store.stop_after_one(tenant.objects["namespace:acme-wh$cleaned"]),
            id="openfga-stops-after-a-namespaces-cut-from-the-warehouse",
        ),
    ],
)
def test_a_cascade_that_fails_part_way_says_what_landed_keeps_the_rest_governed_and_a_reissue_finishes_it(
    tenant: _Tenant,
    fail: Callable[[_Tenant], None],
    openfga_store: Any,  # noqa: ANN401 — the root conftest's OpenFgaStore
) -> None:
    """OpenFGA or the backend stops answering in the middle of the delete.

    The 503 names what is gone. Everything still served keeps its grants, and a grant on a removed namespace no longer
    shows the warehouse. The second call must also find what the first one left: a trashed namespace has no location and
    is found by its name, and a removed one by its `parent` edge on the warehouse, the last tuple a revoke deletes.
    """
    for namespace in ("acme-wh$raw", "acme-wh$cleaned"):
        tenant.create_namespace(namespace)
    assert tenant.client.post("/management/v1/namespace/acme-wh$raw/policy/set", json={"retention_days": 7}).status_code == 200
    raw = tenant.objects["namespace:acme-wh$raw"].partition(":")[2]
    openfga_store.write((user_object(principal_key("bob")), "reader", tenant.objects["namespace:acme-wh$cleaned"]))
    assert tenant.sees_the_warehouse("bob"), "bob's grant lends no sight of the warehouse, so losing it would pass vacuously"
    tables = ["acme-wh$raw$a", "acme-wh$raw$b", "acme-wh$cleaned$c"]
    for table in tables:
        tenant.create_table(table)
    tenant.create_namespace("acme-wh$raw$inner")
    tenant.create_table("acme-wh$raw$inner$d")
    tenant.drop("namespace", "acme-wh$raw$inner", {"behavior": "Cascade"})
    trash_held: list[tuple[TrashKind, str]] = [("table", "acme-wh$raw$inner$d"), ("namespace", "acme-wh$raw$inner")]
    kept = [f"{kind}:{name}" for kind, name in trash_held]
    governed = [f"warehouse:{tenant.warehouse}", "namespace:acme-wh$raw", "namespace:acme-wh$cleaned", *(f"table:{table}" for table in tables)]
    assert tenant.trashed(trash_held) == trash_held and len(tenant.store.naming(tenant.fga(kept))) == len(kept), (
        "nothing kept for an undrop, so its end would pass vacuously"
    )
    before = tenant.store.naming(tenant.fga(governed))
    held = len(tenant.store.tuples)
    fail(tenant)

    partial = tenant.delete_warehouse()

    served = tenant.present(governed)
    gone = [obj for obj in governed if obj not in served]
    ended = [f"{kind}:{name}" for kind, name in trash_held if (kind, name) not in tenant.trashed(trash_held)]
    # Only the edges to removed objects may be missing from the objects still served.
    removed = set(tenant.fga([*gone, *ended]))
    untouched = {obj: {t for t in before[obj] if not set(t) & removed} for obj in tenant.fga(served)}
    now = {obj: {t for t in held if not set(t) & removed} for obj, held in tenant.store.naming(tenant.fga(served)).items()}
    assert now == untouched, "a grant on an object still there was revoked"
    assert (partial.status_code, partial.headers["content-type"]) == (503, "application/problem+json"), partial.text
    report = partial.json()
    said_gone = [*(f"namespace:{name}" for name in report["namespaces_dropped"]), *(f"table:{name}" for name in report["tables_removed"])]
    assert (report["partial"], sorted(said_gone)) == (True, sorted(gone)), "the 503 named other than what is gone"
    assert sorted(report["trash_ended"]) == sorted(ended), "the 503 named other than the trash it ended"
    assert report["tuples_revoked"] == held - len(tenant.store.tuples), "the 503 reported a count the store did not lose"
    # The delete finds the warehouse by its row, so the row must stay until everything else is gone.
    assert seeding.read_warehouse(tenant.database.url, tenant.warehouse) is not None, "the partial delete ended the warehouse's row"
    # The namespace's edge on the warehouse is cut first, so bob's grant on the namespace no longer shows him the
    # warehouse, even while the grant itself still waits to be revoked.
    edge = (tenant.objects["namespace:acme-wh$cleaned"], "child", f"warehouse:{tenant.warehouse}")
    assert tenant.sees_the_warehouse("bob") == (edge in tenant.store.tuples), "a grant on a namespace the cascade began to remove lends sight of its warehouse"
    tenant.store.down = None

    finished = tenant.delete_warehouse()

    assert finished.status_code == 200, finished.text
    assert tenant.trashed(trash_held) == [], "the re-issue left the warehouse's trash behind"
    assert tenant.store.naming(tenant.fga([*governed, *kept])) == {}, "the re-issue left a grant on an object it removed"
    assert (tenant.bucket_exists(), seeding.read_warehouse(tenant.database.url, tenant.warehouse)) == (False, None), "the re-issue left the bucket or its row"
    assert seeding.read_policy(tenant.database.url, "namespace", raw) is None, "the re-issue left a record the catalog kept for a namespace it removed"


def _lose_the_bucket(tenant: _Tenant) -> None:
    """Delete the warehouse's bucket behind the catalog's back."""
    for page in tenant.s3.get_paginator("list_objects_v2").paginate(Bucket=tenant.bucket):
        for held in page.get("Contents", []):
            tenant.s3.delete_object(Bucket=tenant.bucket, Key=held["Key"])
    tenant.s3.delete_bucket(Bucket=tenant.bucket)


class _NoAnswer:
    """An S3 client of a store that answers no call."""

    def __getattr__(self, name: str) -> Callable[..., object]:
        def _call(**_kwargs: object) -> object:
            raise answered(503, "ServiceUnavailable", operation=name)

        return _call


def _the_relay_settles_what_was_left(tenant: _Tenant) -> tuple[int, int]:
    """Run the relay once, after the lease of every request that stopped: the filings it judged, and those it left."""
    age_filings(tenant.database.url)
    assert tenant.client.portal is not None
    report = tenant.client.portal.call(events_relay.tick, Tick(app_of(tenant.client), get_settings()))
    return report.judged, report.left


@pytest.mark.parametrize(
    "made_again",
    [pytest.param(False, id="the-bucket-does-not-exist"), pytest.param(True, id="the-bucket-was-made-again-empty")],
)
def test_a_warehouse_whose_bucket_was_lost_is_deleted_from_the_catalogs_own_records(tenant: _Tenant, moto_url: str, *, made_again: bool) -> None:
    """The bucket lists none of the tables any more, so they are found from the catalog's rows and the permission store.

    Every refusal of an ordinary cascade still holds, and a store that does not answer deletes nothing. A delete that
    stops half way is finished by sending it again, also once the lease of what it filed has passed.
    """
    source, _clone, key = _registered_clone(tenant, moto_url)
    for table in ("acme-wh$raw$a", "acme-wh$raw$leaving", "acme-wh$raw$trashed", "acme-wh$raw$destroyed", "acme-wh$raw$renaming"):
        tenant.create_table(table)
    tenant.set_policy("acme-wh$raw$src")
    tenant.create_namespace("acme-wh$raw$empty")
    tenant.drop("table", "acme-wh$raw$trashed")
    assert tenant.client.post("/v1/table/acme-wh$raw$destroyed/drop?purge=true", json={}).status_code == 200
    renaming = tenant.objects["table:acme-wh$raw$renaming"].partition(":")[2]
    seeding.owe_table_step(tenant.database.url, renaming, step="rename", by="a-request-that-stopped")
    empty = tenant.objects["namespace:acme-wh$raw$empty"].partition(":")[2]
    seeding.put_protection(tenant.database.url, empty, kind="namespace", armed_by="dex~alice")
    other = {"id": "other-wh", "project": PROJECT, "bucket": f"{tenant.bucket}-other"}
    assert tenant.client.post("/management/v1/warehouses", json=other).status_code == 200
    tenant.create_namespace("other-wh$n")
    for clone in ("clone", "copy"):
        source.shallow_clone(f"s3://{other['bucket']}/{clone}", source.version, storage_options=key)
        assert tenant.client.post(f"/v1/table/other-wh$n${clone}/register", json={"location": clone}).status_code == 200
    # The table being renamed is the catalog's timer's to end, so the delete neither names nor ends it.
    tables = ["acme-wh$raw$a", "acme-wh$raw$cleaned", "acme-wh$raw$src"]
    governed = tenant.fga([name for name in tenant.objects if "acme-wh" in name])
    _lose_the_bucket(tenant)
    app = app_of(tenant.client)
    tenant.monkeypatch.setattr(app.state, "bus", tenant.bus)
    # A table whose deregister a request left owed would refuse the delete for as long as the timer cannot settle it.
    leaving = tenant.objects["table:acme-wh$raw$leaving"].partition(":")[2]
    seeding.owe_table_step(tenant.database.url, leaving, step="deregister", by="a-request-that-stopped")
    _the_catalogs_timer_settles(tenant, leaving)
    tenant.monkeypatch.setattr(app.state, "fga", tenant.store)
    assert "acme-wh$raw$leaving" not in [row.name for row in seeding.tables(tenant.database.url)]
    if made_again:
        tenant.s3.create_bucket(Bucket=tenant.bucket)
    tuples, rows = tenant.store.tuples, seeding.tables(tenant.database.url)

    def _delete(**params: str) -> tuple[int, dict[str, Any]]:
        answer = tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={**params, "purge_bucket": str(made_again).lower()})
        return answer.status_code, answer.json()

    def _left() -> list[str]:
        return sorted(row.name for row in seeding.tables(tenant.database.url) if row.name.startswith("acme-wh$"))

    with pytest.MonkeyPatch.context() as outage:
        outage.setattr(warehouses, "object_client", lambda *_args, **_kwargs: _NoAnswer())
        unanswered, _ = _delete(cascade="true", force="true")
    plain, held = _delete()
    protected, armed = _delete(cascade="true")

    refused = (unanswered, plain, held.get("holds"), protected, armed["type"].rpartition("/")[2])
    assert refused == (503, 409, tables, 409, "protectedcontainererror"), (held, armed)
    warehouse = seeding.read_warehouse(tenant.database.url, tenant.warehouse)
    assert (tenant.store.tuples, seeding.tables(tenant.database.url)) == (tuples, rows), "a refused delete changed something"
    assert warehouse is not None and warehouse.deleting_by is None, "a refused delete left the warehouse marked"
    tenant.bus.sent.clear()

    with pytest.MonkeyPatch.context() as during:
        during.setattr(clone_sources, "delete_tag", _a_store_that_will_not_delete_a_tag)
        half, partial = _delete(cascade="true", force="true")
    assert (half, partial.get("tables_removed"), _left()) == (503, tables[:1], ["acme-wh$raw$cleaned", "acme-wh$raw$renaming", "acme-wh$raw$src"]), partial
    settled = _the_relay_settles_what_was_left(tenant)
    assert (settled, tenant.announced_drops()) == ((1, 0), tables[:1]), "the relay told of a table that was not ended, or left the filing"

    tenant.store.stop_after_one(tenant.objects["table:acme-wh$raw$src"])
    stopped, partial = _delete(cascade="true", force="true")
    tenant.store.down = None
    age_filings(tenant.database.url)
    finished, body = _delete(cascade="true", force="true")

    assert (stopped, partial.get("tables_removed"), finished) == (503, tables[1:], 200), (partial, body)
    assert (body["bucket_missing"], body["bucket_purged"], _left()) == (not made_again, made_again, ["acme-wh$raw$renaming"])
    _the_catalogs_timer_settles(tenant, renaming)
    assert tenant.store.naming(governed) == {}, "a grant outlived its object"
    assert (_left(), tenant.has_policy("acme-wh$raw$src")) == ([], False), "a record outlived its table"
    assert [row["dropped_as"] for row in seeding.trashed(tenant.database.url)] == []
    assert sorted(tenant.announced_drops()) == tables
    ended = [tenant.client.post(f"/v1/table/other-wh$n${door}", json={}).status_code for door in ("clone/deregister", "copy/drop?purge=true")]
    assert (ended, seeding.clone_endings(tenant.database.url)) == ([200, 200], []), "a clone of a lost table could not be ended"
    if not made_again:
        answer = tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={"purge_bucket": "true"})
        assert (answer.status_code, answer.json().get("objects_purged")) == (200, 0), answer.text
    assert (seeding.read_warehouse(tenant.database.url, tenant.warehouse), tenant.bucket_exists()) == (None, False)


def test_a_table_lost_after_the_delete_was_planned_keeps_the_warehouse_until_the_delete_sent_again(tenant: _Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once the warehouse's row has ended, nothing would find the table's row and grants."""
    tenant.create_namespace("acme-wh$raw")
    tenant.create_table("acme-wh$raw$t")
    _lose_the_bucket(tenant)
    tenant.s3.create_bucket(Bucket=tenant.bucket)

    async def _none_yet(*_args: object, **_kwargs: object) -> list[object]:
        return []

    def _delete() -> httpx2.Response:
        return tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={"cascade": "true"})

    with monkeypatch.context() as during:
        during.setattr(warehouse_removal, "lost_tables", _none_yet)
        refused = _delete()
    kept = [row.name for row in seeding.tables(tenant.database.url)]
    finished = _delete()

    assert (refused.status_code, refused.json().get("code"), kept) == (503, 17, ["acme-wh$raw$t"]), refused.text
    assert (finished.status_code, finished.json()["tables_removed"], seeding.tables(tenant.database.url)) == (200, ["acme-wh$raw$t"], []), finished.text
    assert (tenant.store.naming(tenant.fga(["namespace:acme-wh$raw", "table:acme-wh$raw$t"])), tenant.bucket_exists()) == ({}, True)


def _a_rename_that_stops_at(tenant: _Tenant, module: ModuleType, function: str, *, into: str = "raw") -> str:
    """Rename a new table `acme-wh$raw$a` to `b` in a request that stops at `function`, and return the table's uuid."""
    for namespace in sorted({"raw", into}):
        tenant.create_namespace(f"acme-wh${namespace}")
    tenant.create_table("acme-wh$raw$a")
    table_uuid = tenant.objects["table:acme-wh$raw$a"].removeprefix("table:")

    def _stops(*_args: object, **_kwargs: object) -> None:
        raise DatabaseUnansweredError("the catalog's database did not answer")

    with pytest.MonkeyPatch.context() as stopping:
        stopping.setattr(module, function, _stops)
        stopped = tenant.client.post("/v1/table/acme-wh$raw$a/rename", json={"new_namespace_id": [WAREHOUSE, into], "new_table_name": "b"})
    assert (stopped.status_code, seeding.owed_tables(tenant.database.url)) == (503, [table_uuid]), stopped.text
    return table_uuid


def _the_catalogs_timer_settles(tenant: _Tenant, table_uuid: str) -> OwedStepsTick:
    """Run the catalog's timer once, after the lease of the request that left the step on the table."""
    seeding.age_table_step(tenant.database.url, table_uuid, by=2 * LEASE)
    assert tenant.client.portal is not None
    app = app_of(tenant.client)
    # The timer needs the app's own OpenFGA client, not the wrapper the doors go through.
    tenant.monkeypatch.setattr(app.state, "fga", tenant.store.real)
    return tenant.client.portal.call(owed_steps.tick, Tick(app, get_settings()))


def test_a_cascade_refused_over_an_unfinished_rename_goes_through_once_the_catalog_finished_the_rename(tenant: _Tenant) -> None:
    """The first table is being renamed, so the delete is refused there. Nothing is gone, so the answer must not say that
    part of the warehouse was deleted.

    A delete that stopped half way leaves its mark on the warehouse. The catalog must finish the rename all the same: the
    delete sent again is refused for as long as the rename is owed. It waits only while a request runs the delete.
    """
    table_uuid = _a_rename_that_stops_at(tenant, table_claims, "settle")

    refused = tenant.delete_warehouse()

    assert (refused.status_code, refused.headers["content-type"], refused.json().get("code")) == (409, "application/problem+json", 14), refused.text
    assert tenant.present(["namespace:acme-wh$raw", "table:acme-wh$raw$b"]) == ["namespace:acme-wh$raw", "table:acme-wh$raw$b"]
    with psycopg.connect(tenant.database.url, autocommit=True) as connection:
        connection.execute("UPDATE rask.warehouses SET deleting_by = 'user:another', deleting_attempt = 'another', deleting_since = now()")
        waited = _the_catalogs_timer_settles(tenant, table_uuid)
        connection.execute("UPDATE rask.warehouses SET deleting_attempt = NULL, deleting_since = NULL")
    assert waited.settled == 0, "the rename was finished in a warehouse while a request was deleting it"
    settled = _the_catalogs_timer_settles(tenant, table_uuid)
    row = seeding.read_table(tenant.database.url, table_uuid)
    assert row is not None and (settled.settled, row.name, row.owed_step) == (1, "acme-wh$raw$b", None), settled
    ended = tenant.delete_warehouse()
    assert (ended.status_code, seeding.read_table(tenant.database.url, table_uuid)) == (200, None), ended.text


def test_a_table_left_without_a_name_ends_after_its_warehouse(tenant: _Tenant) -> None:
    """A rename into another namespace stops when the old name is gone and the new one is not registered yet. No namespace
    lists the table then, so the delete of the warehouse does not find it and only the catalog's timer can end it."""
    table_uuid = _a_rename_that_stops_at(tenant, rename, "_register_destination", into="served")

    ended = tenant.delete_warehouse()
    settled = _the_catalogs_timer_settles(tenant, table_uuid)

    left = (seeding.read_table(tenant.database.url, table_uuid), tenant.store.naming([f"table:{table_uuid}"]))
    assert (ended.status_code, settled.settled, *left) == (200, 1, None, {}), ended.text


def _a_store_that_will_not_delete_a_tag(source_location: str, tag: str, *, storage_options: StorageOptions) -> bool:
    raise OSError(f"the store did not answer the delete of {tag} on {source_location}")


def _registered_clone(tenant: _Tenant, moto_url: str) -> tuple[lance.LanceDataset, str, dict[str, str]]:
    """Create `raw$src` and register a shallow clone of it as `raw$cleaned`.

    Returns the source, the clone's location and the store key.
    """
    tenant.create_namespace("acme-wh$raw")
    tenant.create_table("acme-wh$raw$src")
    key = {"aws_endpoint": moto_url, "aws_access_key_id": "test", "aws_secret_access_key": "test", "aws_region": "us-east-1", "aws_allow_http": "true"}
    source = lance.dataset(tenant.client.post("/v1/table/acme-wh$raw$src/describe", json={}).json()["location"], storage_options=key)
    clone = f"s3://{tenant.bucket}/cleaned"
    source.shallow_clone(clone, source.version, storage_options=key)
    assert tenant.client.post("/v1/table/acme-wh$raw$cleaned/register", json={"location": "cleaned"}).status_code == 200
    return source, clone, key


def test_a_cascade_that_cannot_delete_a_clones_tag_keeps_the_clones_location_until_the_finish(
    tenant: _Tenant, moto_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A tag on its source keeps the files a clone reads. While the store will not delete that tag, the clone's location
    must stay taken, or the next clone registered there would inherit the tag.

    The catalog's timer releases the tag and the row once the request's lease is out. The finish door then records which
    clone ended, and the warehouse can be purged.
    """
    source, clone, key = _registered_clone(tenant, moto_url)
    clone_uuid = str(tenant.client.post("/v1/table/acme-wh$raw$cleaned/describe", json={}).json()["properties"][UUID_PROPERTY])
    sources = base_registry.clone_source_locations(base_registry.read_base_record(app_of(tenant.client).state.database, clone))
    real_delete = clone_sources.delete_tag
    tenant.monkeypatch.setattr(clone_sources, "delete_tag", _a_store_that_will_not_delete_a_tag)

    ended = tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={"cascade": "true"})

    held = seeding.table_at(tenant.database.url, clone)
    detached = tenant.client.post("/v1/table/acme-wh$raw$cleaned/describe", json={}).status_code
    assert (ended.status_code, ended.json().get("code"), detached) == (503, 17, 404), ended.text
    assert held is not None and (held.name, held.owed_step) == ("acme-wh$raw$cleaned", "deregister"), (
        "the clone's location was freed with its tag still standing"
    )
    tenant.monkeypatch.setattr(clone_sources, "delete_tag", real_delete)
    settled = _the_catalogs_timer_settles(tenant, clone_uuid)
    released = [tag for tag in lance.dataset(source.uri, storage_options=key).tags.list() if tag.startswith(clone_sources.TAG_PREFIX)]
    assert (settled.settled, released, seeding.table_at(tenant.database.url, clone)) == (1, [], None), settled
    # The finish leaves a new ending alone, since the door that filed it may still be at work, so this one is aged.
    tenant.monkeypatch.setattr(request_lease, "LEASE", timedelta(0))
    (listed,) = tenant.client.get("/management/v1/clone-endings").json()["endings"]
    caplog.set_level(logging.INFO, logger=AUDIT_LOGGER)
    finished = tenant.client.post(f"/management/v1/clone-endings/{listed['digest']}/{listed['filing']}/finish")
    assert (finished.status_code, finished.json()) == (200, {"tags_released": 0, "kept": False}), finished.text
    (record,) = [r.__dict__ for r in caplog.records if r.__dict__.get("audit.action") == AuditAction.CLONE_ENDING_FINISH]
    assert (record["audit.outcome"], record["audit.resource"], record["audit.table"]) == (AuditOutcome.SUCCESS, f"table:{clone_uuid}", "acme-wh$raw$cleaned")
    assert sources, "precondition: the clone's base record names the source its tag is on"
    assert tenant.delete_warehouse().status_code == 200


def test_a_purging_cascade_whose_clone_ending_cannot_be_filed_deletes_nothing(tenant: _Tenant, moto_url: str) -> None:
    """The database does not answer when the end of the clone is recorded. That comes before any delete, so the table is
    whole when the call is sent again."""
    _registered_clone(tenant, moto_url)
    reached: list[str] = []
    real_directories = data_directories.delete_table_directories

    def _directories(*args: Any, **kwargs: Any) -> object:  # noqa: ANN401 — the deleter's own arguments, passed on
        reached.append(str(kwargs.get("uuid")))
        return real_directories(*args, **kwargs)

    async def _a_database_that_will_not_file(*_args: object, **_kwargs: object) -> object:
        raise DatabaseUnansweredError("the catalog's database did not answer the filing")

    tenant.monkeypatch.setattr(data_directories, "delete_table_directories", _directories)
    tenant.monkeypatch.setattr(clone_ending_records, "file", _a_database_that_will_not_file)

    ended = tenant.delete_warehouse()

    described = tenant.client.post("/v1/table/acme-wh$raw$cleaned/describe", json={})
    cleaned = described.json().get("properties", {}).get(UUID_PROPERTY)
    assert (ended.status_code, ended.json().get("code"), described.status_code, cleaned in reached) == (503, 17, 200, False), ended.text


def _a_store_that_will_not_delete_directories(tenant: _Tenant) -> None:
    def _refused(*_args: object, **_kwargs: object) -> object:
        raise OSError("the store did not answer the delete")

    tenant.monkeypatch.setattr(data_directories, "delete_table_directories", _refused)


def _a_backend_that_will_not_deregister(tenant: _Tenant) -> None:
    real_call = native.call

    def _call(ns: LanceNamespace, operation: str, *args: object) -> object:
        if operation == "deregister_table":
            raise OSError("the namespace backend did not answer")
        return real_call(ns, operation, *args)

    tenant.monkeypatch.setattr(native, "call", _call)


def _a_backend_that_removes_the_row_and_answers_not_found(tenant: _Tenant) -> None:
    real_call = native.call
    removed: list[bool] = []

    def _call(ns: LanceNamespace, operation: str, *args: object) -> object:
        if operation == "deregister_table" and not removed:
            real_call(ns, operation, *args)
            removed.append(True)
            raise TableNotFoundError("another request removed the row first")
        return real_call(ns, operation, *args)

    tenant.monkeypatch.setattr(native, "call", _call)


@pytest.mark.parametrize(
    ("failing", "answered", "ending_stands"),
    [
        pytest.param(_a_store_that_will_not_delete_directories, (503, 17, 200), False, id="directory-delete-before-the-native-call"),
        pytest.param(_a_backend_that_will_not_deregister, (503, 17, 200), True, id="the-native-call-failed"),
        pytest.param(_a_backend_that_removes_the_row_and_answers_not_found, (200, None, 403), True, id="the-native-call-answered-not-found"),
    ],
)
def test_a_purging_cascade_that_fails_on_a_clone_removes_its_ending_only_if_it_never_reached_the_row(
    tenant: _Tenant, moto_url: str, failing: Callable[[_Tenant], None], answered: tuple[int, int | None, int], ending_stands: bool
) -> None:
    """A failure while the clone's files are deleted leaves the clone in place, so the recorded ending is taken back.

    Once the backend was asked to deregister the clone, the ending stays whatever the answer was: another request may
    have taken the name since, and only the finish door can tell. A describe of the clone answers 403 once the warehouse
    is gone, since alice's grants went with it.
    """
    _, clone, _ = _registered_clone(tenant, moto_url)
    failing(tenant)

    ended = tenant.delete_warehouse()

    described = tenant.client.post("/v1/table/acme-wh$raw$cleaned/describe", json={}).status_code
    assert (ended.status_code, ended.json().get("code"), described) == answered, ended.text
    assert bool(seeding.clone_endings(tenant.database.url)) is ending_stands
    held = seeding.table_at(tenant.database.url, clone)
    assert (held.name if held is not None else None) == ("acme-wh$raw$cleaned" if ended.status_code == 503 else None), f"the clone's location is left as {held}"


def test_a_warehouse_delete_refuses_every_rename_beneath_it_and_ends_each_table_it_listed(tenant: _Tenant) -> None:
    """Two tables are renamed into another namespace while the first of them is being removed.

    That one is held by its removal. The other would arrive in a namespace the delete may already have dropped, so it is
    put back under its name, where the delete finds it.
    """
    for namespace in ("acme-wh$raw", "acme-wh$served"):
        tenant.create_namespace(namespace)
    for table in ("acme-wh$raw$a", "acme-wh$raw$t"):
        tenant.create_table(table)
    tables = {name: tenant.objects[f"table:acme-wh$raw${name}"] for name in ("a", "t")}
    real_call = native.call
    renamed: dict[str, tuple[int, int | None]] = {}
    pending = [True]

    def _call(ns: LanceNamespace, operation: str, *args: object) -> object:
        # Disarmed first, because the rival's own request comes through here too.
        if operation == "deregister_table" and pending:
            pending.clear()
            for name in tables:
                answered = tenant.client.post(f"/v1/table/acme-wh$raw${name}/rename", json={"new_namespace_id": [WAREHOUSE, "served"], "new_table_name": name})
                renamed[name] = (answered.status_code, answered.json().get("code"))
        return real_call(ns, operation, *args)

    tenant.monkeypatch.setattr(native, "call", _call)

    ended = tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={"cascade": "true"})

    assert renamed == dict.fromkeys(tables, (409, ConcurrentModificationError.code))
    assert (
        ended.status_code,
        tenant.present([f"table:{namespace}${name}" for namespace in ("acme-wh$raw", "acme-wh$served") for name in tables]),
        tenant.store.naming(list(tables.values())),
    ) == (200, [], {}), ended.text


@pytest.mark.parametrize(
    ("started_before", "created"),
    [
        pytest.param(False, 200, id="its-own-mark-goes"),
        pytest.param(True, 409, id="the-mark-of-an-earlier-delete-stays"),
    ],
)
def test_a_refused_warehouse_delete_takes_back_only_the_mark_it_set(tenant: _Tenant, started_before: bool, created: int) -> None:
    """A table whose namespace is gone is in no listing, so only the delete's first step finds it and is refused.

    A delete that started earlier may have removed something, so its mark must keep refusing creates.
    """
    tenant.create_namespace("acme-wh$raw")
    tenant.create_table("acme-wh$raw$t")
    root = tenant.client.get(f"/management/v1/warehouses/{WAREHOUSE}").json()["root_uri"].rstrip("/")
    lance.dataset(f"{root}/__manifest", storage_options=get_settings().storage_options().in_clear()).delete("object_id = 'acme-wh$raw'")
    if started_before:
        with psycopg.connect(tenant.database.url, autocommit=True) as connection:
            connection.execute("UPDATE rask.warehouses SET deleting_by = 'user:earlier' WHERE id = %s", (WAREHOUSE,))

    refused = tenant.client.delete(f"/management/v1/warehouses/{WAREHOUSE}")

    held = refused.json()
    assert (refused.status_code, held["code"], held.get("holds")) == (409, NamespaceNotEmptyError.code, ["acme-wh$raw$t"]), refused.text
    answer = tenant.client.post("/v1/namespace/acme-wh$next/create", json={})
    assert answer.status_code == created, answer.text


class _ParkedDrop:
    """The plain drop of one namespace, held between its fence and the backend's own drop until `go` is set.

    A modifier of the namespace sends it, because the warehouse's owner may drop a namespace the trash still needs.
    """

    def __init__(self, tenant: _Tenant, namespace: str) -> None:
        granted = tenant.client.post(f"/management/v1/namespace/{namespace}/access/grant", json={"user": "dex~mona", "relation": "modifier"})
        assert granted.status_code == 200, granted.text
        self.parked, self.go = threading.Event(), threading.Event()
        self.answers: list[httpx2.Response] = []
        self._tenant, self._namespace = tenant, namespace
        self._thread = threading.Thread(target=self._send)
        real_call = native.call

        def _call(ns: LanceNamespace, operation: str, *args: Any) -> object:  # noqa: ANN401 — the backend's requests
            if operation == "drop_namespace" and args[0].id == namespace.split("$") and not self.parked.is_set():
                self.parked.set()
                assert self.go.wait(60)
            return real_call(ns, operation, *args)

        tenant.monkeypatch.setattr(native, "call", _call)

    def _send(self) -> None:
        self.answers.append(self._tenant.client.post(f"/v1/namespace/{self._namespace}/drop", json={}, headers=self._tenant.bearer("mona")))

    def start(self) -> None:
        self._thread.start()

    def finish(self) -> int:
        """Let the drop go on, and answer its status."""
        self.go.set()
        self._thread.join(60)
        return self.answers[0].status_code


def _nested(tenant: _Tenant) -> list[str]:
    """A namespace, one in it and a table in that, each as `<kind>:<name>`."""
    tenant.create_namespace("acme-wh$p")
    tenant.create_namespace("acme-wh$p$c")
    tenant.create_table("acme-wh$p$c$t")
    return ["namespace:acme-wh$p", "namespace:acme-wh$p$c", "table:acme-wh$p$c$t"]


@pytest.mark.parametrize(
    ("dropped", "body", "fenced"),
    [
        pytest.param("namespace/acme-wh$p", {"behavior": "Cascade"}, "acme-wh$p$c", id="a-cascade-over-the-namespace-being-dropped"),
        pytest.param("namespace/acme-wh$p$c", {"behavior": "Cascade"}, "acme-wh$p", id="a-cascade-beneath-it"),
        pytest.param("table/acme-wh$p$c$t", {}, "acme-wh$p$c", id="a-table-in-it"),
    ],
)
def test_nothing_goes_into_the_trash_out_of_a_namespace_another_request_is_dropping(tenant: _Tenant, dropped: str, body: dict[str, str], fenced: str) -> None:
    held = _nested(tenant)
    plain = _ParkedDrop(tenant, fenced)
    plain.start()
    assert plain.parked.wait(60)

    recoverable = tenant.client.post(f"/v1/{dropped}/drop", json=body)

    status = plain.finish()
    refused = (recoverable.status_code, recoverable.json().get("code"), seeding.trashed(tenant.database.url))
    assert refused == (409, ConcurrentModificationError.code, []), recoverable.text
    assert (status, tenant.present(held)) == (409, held)


@pytest.fixture
def _several_connections(catalog_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RASK_DATABASE_POOL_SIZE", "4")


@pytest.mark.usefixtures("_several_connections")
@pytest.mark.parametrize(
    ("dropped", "body", "above"),
    [
        pytest.param("table/acme-wh$p$c$t", {}, "acme-wh$p$c", id="a-table"),
        pytest.param("namespace/acme-wh$p$c", {"behavior": "Cascade"}, "acme-wh$p", id="a-cascade"),
    ],
)
def test_a_namespace_is_not_dropped_while_something_beneath_it_is_going_into_the_trash(tenant: _Tenant, dropped: str, body: dict[str, str], above: str) -> None:
    """Were both answered 200, the trash would keep an object whose namespace is gone, which no undrop can restore."""
    held = _nested(tenant)
    plain = _ParkedDrop(tenant, above)
    kept: list[httpx2.Response] = []
    recoverable = threading.Thread(target=lambda: kept.append(tenant.client.post(f"/v1/{dropped}/drop", json=body)))

    with psycopg.connect(tenant.database.url) as holder:
        # The table's row is the last one either drop marks, so its transaction stays open past its look at the fences.
        table_uuid = tenant.objects["table:acme-wh$p$c$t"].partition(":")[2]
        holder.execute("SELECT 1 FROM rask.governed_objects WHERE object_uuid = %s FOR UPDATE", (table_uuid,))
        recoverable.start()
        until_waiting_on_a_lock(tenant.database, 1)
        plain.start()
        until_waiting_on_a_lock(tenant.database, 2, unless=plain.parked.is_set)
    recoverable.join(60)
    status = plain.finish()

    assert (kept[0].status_code, status) == (200, 409), (kept[0].text, plain.answers[0].text)
    undropped = tenant.client.post(f"/management/v1/{dropped}/undrop", json={})
    assert (undropped.status_code, tenant.present(held)) == (200, held), undropped.text
