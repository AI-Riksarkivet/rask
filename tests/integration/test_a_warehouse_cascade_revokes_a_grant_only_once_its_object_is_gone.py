"""[[LH-495]] A warehouse cascade revokes a grant only once its object is gone, and a re-issue finishes what a failure left.

A cascade that revokes before it removes strands live data. A namespace drop on the `dir` backend is Restrict, so a
namespace still holding a table refuses it, and every table under it has by then lost the grants its owner reads it
through. Measured on the live estate 2026-10-15: `lh467-8ba7d771-bronze$t`, still in its namespace, answered 403
`can_get_metadata required` to the estate admin who owns it through that namespace, and the reconciler reported it in
`ungoverned_tables`. The same reconcile reported 17 `ghost_tables`, each a scratch tenant's table that a recoverable
drop had detached: the grants that drop keeps for an undrop (#75) outlived the trash record the warehouse delete
clears with the warehouse.

ONE TENANT ON MOTO: the catalog as deployed, its warehouse bucket provisioned through the create door, its namespaces and
tables created as `acme-wh$...` names through the namespace doors on real pylance, a loopback Dex signing alice in and a
real OpenFGA on a store of the test's own holding what the doors seed and revoke. alice administers the estate, so she
makes the project and administers it, and owns everything in its warehouse through its parent edges. A table's tuples are
what its owner reads it through. Where OpenFGA stops answering part-way, the client the catalog holds is wrapped to refuse
the chosen revokes, every other call reaching the store.
"""

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import boto3
import httpx2
import lance
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from lance_namespace import ConcurrentModificationError, LanceNamespace, TableNotFoundError
from openfga_sdk import OpenFgaClient
from openfga_sdk.client.models import ClientWriteRequest

from catalog.api import owed_steps
from catalog.api.dependencies import get_control_emitter
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import get_settings
from catalog.services import clone_ending_records, request_lease
from catalog.services.owed_lineage import BusEmitter, LineageWiring
from catalog.services.owed_publisher import OwedPublisher
from catalog.services.request_lease import LEASE
from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE
from lakehouse.governed.audit import AUDIT_LOGGER, AuditAction, AuditOutcome
from lakehouse.governed.fga_ids import user_object
from lakehouse.naming import UUID_PROPERTY
from lakehouse.problems.ns_errors import DatabaseUnansweredError
from lakehouse.records import base_registry, clone_sources, data_directories, object_records
from lakehouse.records.trash import TrashKind
from lakehouse.storage.client import S3Client
from lakehouse.storage.options import StorageOptions
from tests import seeding
from tests.app_state import app_of
from tests.bus_double import BusDouble
from tests.control_emitter_double import ControlEmitterDouble
from tests.governed_catalog import ROWS, GovernedCatalog, StoreTuples
from tests.integration.openfga_grants import principal_key
from tests.postgres_server import PostgresDatabase


PROJECT = "acme"
WAREHOUSE = "acme-wh"


class _Outage:
    """The catalog's OpenFGA client, refusing the revokes of ``down`` after the first ``spared``, as an OpenFGA that
    stopped answering does; every other call reaches the real store, which :attr:`tuples` reads back as an auditor
    does."""

    def __init__(self, client: OpenFgaClient, store: Any) -> None:  # noqa: ANN401 — the root conftest's OpenFgaStore
        self._held = StoreTuples(store)
        self._client = client
        self.down: str | None = None
        self.spared = 0

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 — every other call is the real client's
        return getattr(self._client, name)

    @property
    def real(self) -> OpenFgaClient:
        """The client every call this outage spares reaches."""
        return self._client

    @property
    def tuples(self) -> set[tuple[str, str, str]]:
        return self._held.tuples

    def naming(self, objects: list[str]) -> dict[str, set[tuple[str, str, str]]]:
        return self._held.naming(objects)

    def stop_after_one(self, obj: str) -> None:
        """Refuse every revoke naming ``obj`` after the first, as an OpenFGA that stops answering part-way through them."""
        self.down, self.spared = obj, 1

    async def write(self, body: ClientWriteRequest, options: dict[str, Any] | None = None) -> Any:  # noqa: ANN401 — the SDK's own answer
        if self.down is not None and any(self.down in (t.user, t.object) for t in body.deletes or []):
            if self.spared == 0:
                raise OSError("openfga did not answer")
            self.spared -= 1
        return await self._client.write(body, options)


class _Tenant:
    """Project ``acme`` and its warehouse on a bucket of its own, driven by the project's admin."""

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
        #: The uuid each table's policy is kept under, as the policy door answered it (ADR 0173 §8).
        self.policy_uuids: dict[str, str] = {}
        #: The FGA object each ``<kind>:<name>`` this tenant made is governed as (ADR 0173 §8): its warehouse by id,
        #: every table and namespace by the uuid it was minted.
        self.objects: dict[str, str] = {f"warehouse:{WAREHOUSE}": f"warehouse:{WAREHOUSE}"}

    def _minted(self, kind: str, name: str) -> None:
        answer = self.client.post(f"/v1/{kind}/{name}/describe", json={})
        assert answer.status_code == 200, answer.text
        self.objects[f"{kind}:{name}"] = f"{kind}:{answer.json()['properties'][UUID_PROPERTY]}"

    def fga(self, named: list[str]) -> list[str]:
        """The FGA objects ``named`` (each ``<kind>:<name>``) are governed as."""
        return [self.objects[name] for name in named]

    def break_record_store_once(self) -> None:
        """Fail the next end of an object's control-root records, as a control root that does not answer once."""
        real = object_records.end_object_records
        failed: list[str] = []

        def end_object_records(control_root: str, storage_options: StorageOptions, kind: str, *, uuid: str) -> list[str]:
            if not failed:
                failed.append(uuid)
                raise OSError("the control root did not answer")
            return real(control_root, storage_options, kind, uuid=uuid)

        self.monkeypatch.setattr(object_records, "end_object_records", end_object_records)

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
        """Those of ``(kind, id)`` the trash still holds a record dropped under that name for."""
        held = {(row["kind"], row["dropped_as"]) for row in seeding.trashed(self.database.url)}
        return [each for each in objects if each in held]

    def trash_locations(self, tables: list[str]) -> list[str]:
        """Where each of ``tables``' trash records says its bytes are."""
        held = [row for row in seeding.trashed(self.database.url) if row["kind"] == "table"]
        return [row["location"] for table in tables for row in held if row["dropped_as"] == table]

    def base_recorded(self, locations: list[str]) -> list[str]:
        """Those of ``locations`` the catalog's database still keeps a base record for."""
        return [location for location in locations if base_registry.read_base_record(app_of(self.client).state.database, location) is not None]

    def has_policy(self, table: str) -> bool:
        """Whether the policy :meth:`set_policy` set on ``table`` still stands, read under the uuid it is kept by."""
        return seeding.read_policy(self.database.url, "table", self.policy_uuids[table]) is not None

    def present(self, objects: list[str]) -> list[str]:
        """Those of ``objects`` the catalog still serves, each asked through its own door."""
        served: list[str] = []
        for obj in objects:
            kind, _, name = obj.partition(":")
            answer = self.client.get(f"/management/v1/warehouses/{name}") if kind == "warehouse" else self.client.post(f"/v1/{kind}/{name}/exists", json={})
            # alice owns everything the warehouse holds, so a refusal means the name holds no object: an absent name is
            # answered 404 only under a parent namespace that still holds one, whose read rung vouches for asking.
            absent = (404,) if kind == "warehouse" else (404, 403)
            assert answer.status_code in (200, *absent), f"{obj}: {answer.status_code} {answer.text}"
            if answer.status_code == 200:
                served.append(obj)
        return served

    def sees_the_warehouse(self, person: str) -> bool:
        """Whether ``person`` is answered the warehouse's own describe, the read `can_get_metadata` on it opens."""
        bearer = f"Bearer {self._dex.mint(person, connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"
        answer = self.client.post(f"/v1/namespace/{self.warehouse}/describe", json={}, headers={"Authorization": bearer})
        assert answer.status_code in {200, 403, 404}, answer.text
        return answer.status_code == 200

    def announced_drops(self) -> list[str]:
        """The tables lineage was told stopped existing, in the order it was told."""
        return [str(event["dataset"]["name"]) for event in self.bus.events if _lifecycle(event) == "DROP"]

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
    """The catalog as deployed on a control bucket of its own, as alice, the estate's admin."""
    control = f"lh495-{uuid.uuid4().hex[:10]}"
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
    # The estate's admin, and its reclaimer, which the clone-ending doors ask.
    alice = f"user:{GovernedCatalog.IDP}~alice"
    openfga_store.write((alice, "admin", "estate:rask"), (alice, "reclaimer", "estate:rask"))
    bearer = {"Authorization": f"Bearer {dex_issuer.mint('alice', connector=GovernedCatalog.CONNECTOR, audience='lance-catalog')}"}

    with TestClient(app, headers=bearer) as client:
        store = _Outage(app.state.fga, openfga_store)
        monkeypatch.setattr(app.state, "fga", store)
        # Each announcement is a row the door publishes once it is owed.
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


def test_a_cascade_removes_every_table_and_namespace_then_revokes_their_grants(tenant: _Tenant) -> None:
    """Tables under a namespace of the warehouse and under a nested one are detached, each location free again, and so is the
    namespace subtree. The warehouse's own trash ends with it: a table a recoverable drop detached, a namespace a
    recoverable cascade dropped with its table, and a trashed table whose namespace was dropped since each lose the grants,
    policy and records their undrop needed, a table's base record among them. The count the door reports is what the store
    lost.

    A table no row identifies (a schema revision that removed the catalog's records left it, ADR 0230 §13) holds no grant,
    trash or provenance the catalog could end, so the cascade detaches it and its bytes go with the purge. Measured live
    2026-12-12: the purge of an adopted bucket whose ``__manifest`` still listed two such tables answered 500."""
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
    assert sorted(tenant.announced_drops()) == ["acme-wh$raw$a", "acme-wh$raw$b", "acme-wh$raw$inner$c"]
    assert not tenant.bucket_exists()
    # The table no row identifies is detached, announced by name as its deregister announces it, and its base record goes
    # with the bucket's purge.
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
        pytest.param(lambda tenant: tenant.break_record_store_once(), id="the-control-root-fails-after-a-revoke"),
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
    """OpenFGA stops answering part-way through one object's grants, among a namespace's objects or among the
    trash the warehouse ends, or after the cascade's first delete, the cut of a removed namespace's edge on the
    warehouse; the control root fails once the first trashed object's grants are gone, or the backend does not answer one
    table's detach, which leaves its row and the claim the cascade held it by: the 503 names exactly what is gone and
    counts what the store lost, every object the catalog still serves keeps every grant but the edges to what is gone, a
    grant on a removed namespace lends no sight of the warehouse, and the same call issued again finishes the delete,
    ending the records the catalog kept for what it removed. The trash holds a nested namespace a recoverable cascade
    detached, which names no location: its name, which begins with the warehouse's, is what ties it to this warehouse, so
    the re-issue finds it by name; a namespace the first attempt removed is found by its ``parent`` edge on the
    warehouse, the last tuple a revoke deletes."""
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
    # The edge a removed object left on its parent goes with that object's revoke, whenever it lands, a trashed object's
    # as its trash ends: every other tuple on a served object stays.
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
    # The row is what the door is addressed by, so it stands until the delete that ends it has removed everything else.
    assert seeding.read_warehouse(tenant.database.url, tenant.warehouse) is not None, "the partial delete ended the warehouse's row"
    # The cascade cuts a namespace's edge on the warehouse first, so a grant on one it has begun to remove lends no sight
    # of the warehouse while that grant waits for the re-issue's revoke (the cut-then-stop case leaves bob's grant held).
    edge = (tenant.objects["namespace:acme-wh$cleaned"], "child", f"warehouse:{tenant.warehouse}")
    assert tenant.sees_the_warehouse("bob") == (edge in tenant.store.tuples), "a grant on a namespace the cascade began to remove lends sight of its warehouse"
    tenant.store.down = None

    finished = tenant.delete_warehouse()

    assert finished.status_code == 200, finished.text
    assert tenant.trashed(trash_held) == [], "the re-issue left the warehouse's trash behind"
    assert tenant.store.naming(tenant.fga([*governed, *kept])) == {}, "the re-issue left a grant on an object it removed"
    assert (tenant.bucket_exists(), seeding.read_warehouse(tenant.database.url, tenant.warehouse)) == (False, None), "the re-issue left the bucket or its row"
    assert seeding.read_policy(tenant.database.url, "namespace", raw) is None, "the re-issue left a record the catalog kept for a namespace it removed"


def test_a_cascade_refused_before_anything_landed_answers_its_refusal(tenant: _Tenant) -> None:
    """A cascade refused at its first table, on whose row a rename in flight owes its step, has removed nothing: the
    refusal is its answer, never a partial delete that counts nothing and asks for a re-issue ([[LH-572]])."""
    tenant.create_namespace("acme-wh$raw")
    tenant.create_table("acme-wh$raw$a")
    table_uuid = tenant.client.post("/v1/table/acme-wh$raw$a/describe", json={}).json()["properties"][UUID_PROPERTY]
    seeding.owe_table_step(tenant.database.url, table_uuid, step="rename", by="a-rename-in-flight")

    refused = tenant.delete_warehouse()

    assert (refused.status_code, refused.headers["content-type"], refused.json().get("code")) == (409, "application/problem+json", 14), refused.text
    assert tenant.present(["namespace:acme-wh$raw", "table:acme-wh$raw$a"]) == ["namespace:acme-wh$raw", "table:acme-wh$raw$a"]


def _a_store_that_will_not_delete_a_tag(source_location: str, tag: str, *, storage_options: StorageOptions) -> bool:
    raise OSError(f"the store did not answer the delete of {tag} on {source_location}")


def _registered_clone(tenant: _Tenant, moto_url: str) -> tuple[lance.LanceDataset, str, dict[str, str]]:
    """``raw$src`` in the warehouse and a shallow clone of it registered as ``raw$cleaned``: the source, the clone's
    location and the store key."""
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
    """A cascade keeping its bucket ends what the catalog promised a clone before it frees the clone's location, as the
    deregister door does (ADR 0198 §1): a tag the store will not delete leaves the clone's row holding the location, its
    deregister owed, so no clone registered there next takes it while the old tag stands. Once the lease a request runs
    for is out, the catalog's timer settles the deregister: it releases the tag and ends the row. The ending the cascade
    filed first is then finished by the catalog's finish door, as maintenance's audit asks it, which finds the holds
    released and records on the audit trail which clone it ended, and the warehouse is then purged with its source."""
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
    seeding.age_table_step(tenant.database.url, clone_uuid, by=2 * LEASE)
    assert tenant.client.portal is not None
    app = app_of(tenant.client)
    # The catalog's timer is handed the OpenFGA client the app wired, which the outage stands in front of for the doors.
    tenant.monkeypatch.setattr(app.state, "fga", tenant.store.real)
    settled = tenant.client.portal.call(owed_steps.tick, Tick(app, get_settings()))
    released = [tag for tag in lance.dataset(source.uri, storage_options=key).tags.list() if tag.startswith(clone_sources.TAG_PREFIX)]
    assert (settled.settled, released, seeding.table_at(tenant.database.url, clone)) == (1, [], None), settled
    # The ending was filed a moment ago; a finish acts on it only once the door that filed it can no longer be at work.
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
    """A purging cascade files a clone's ending in the transaction of its mark on the clone's row, before it deletes
    anything: a filing the database does not answer answers 503 with the mark rolled back, the clone's row in place and its
    data directories never reached, so a re-issue finds the table whole."""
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
    """A purging cascade deletes a clone's data directories after filing its ending and before touching its row: a delete
    that fails leaves the row, and with it the clone's holds, its own, so the cascade removes the ending it filed. A native
    deregister that was attempted leaves the ending, whatever it answered (a failure with the row in place, or
    TableNotFound once another request removed it): no read tells the cascade whether the row it then finds is still the
    clone's, and the finish judges it. Once the warehouse is gone its grants are too, so alice sees nothing above the
    clone's name and a describe of it is refused 403 rather than answered 404, and the clone's row is gone with it. A
    cascade that failed keeps the clone's row, the step it owed put back or left to the catalog's timer."""
    _, clone, _ = _registered_clone(tenant, moto_url)
    failing(tenant)

    ended = tenant.delete_warehouse()

    described = tenant.client.post("/v1/table/acme-wh$raw$cleaned/describe", json={}).status_code
    assert (ended.status_code, ended.json().get("code"), described) == answered, ended.text
    assert bool(seeding.clone_endings(tenant.database.url)) is ending_stands
    held = seeding.table_at(tenant.database.url, clone)
    assert (held.name if held is not None else None) == ("acme-wh$raw$cleaned" if ended.status_code == 503 else None), f"the clone's location is left as {held}"


def test_a_cascade_holds_the_table_it_is_detaching_and_ends_none_renamed_out_before_its_turn(tenant: _Tenant) -> None:
    """A warehouse cascade holds each table's claim fenced while it detaches it, as the deregister door does ([[LH-586]]).
    As the first row is about to go, both tables of a namespace are renamed into another namespace of the
    warehouse: the one being detached refuses, and the other, whose turn has not come, moves. The cascade ends only
    what it detached, so the moved table keeps every grant under its new name. It now stands in a namespace the cascade
    listed as empty, so the call answers what landed, for a re-issue to finish."""
    for namespace in ("acme-wh$raw", "acme-wh$served"):
        tenant.create_namespace(namespace)
    for table in ("acme-wh$raw$a", "acme-wh$raw$t"):
        tenant.create_table(table)
    tables = {name: tenant.objects[f"table:acme-wh$raw${name}"] for name in ("a", "t")}
    held = {name: tenant.store.naming([obj])[obj] for name, obj in tables.items()}
    real_call = native.call
    renamed: dict[str, tuple[int, int | None]] = {}
    pending = [True]

    def _call(ns: LanceNamespace, operation: str, *args: object) -> object:
        # One shot, and disarmed before a rival sends anything: its own request reaches the backend through this too.
        if operation == "deregister_table" and pending:
            pending.clear()
            for name in tables:
                answered = tenant.client.post(f"/v1/table/acme-wh$raw${name}/rename", json={"new_namespace_id": [WAREHOUSE, "served"], "new_table_name": name})
                renamed[name] = (answered.status_code, answered.json().get("code"))
        return real_call(ns, operation, *args)

    tenant.monkeypatch.setattr(native, "call", _call)

    ended = tenant.client.delete(f"/management/v1/warehouses/{tenant.warehouse}", params={"cascade": "true"})

    assert sorted(renamed.values(), key=str) == [(200, None), (409, ConcurrentModificationError.code)], renamed
    (moved,) = [name for name, answer in renamed.items() if answer[0] == 200]
    (taken,) = [name for name in tables if name != moved]
    raw, served = tenant.objects["namespace:acme-wh$raw"], tenant.objects["namespace:acme-wh$served"]
    whole_in_served = {tuple(served if part == raw else part for part in triple) for triple in held[moved]}
    assert (
        (ended.status_code, ended.json().get("code")),
        tenant.present([f"table:{namespace}${name}" for namespace in ("acme-wh$raw", "acme-wh$served") for name in tables]),
        tenant.store.naming([tables[moved]]),
        tenant.store.naming([tables[taken]]),
    ) == ((503, 17), [f"table:acme-wh$served${moved}"], {tables[moved]: whole_in_served}, {}), ended.text
