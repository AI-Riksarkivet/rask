"""Maintenance's drift report: where the catalog's records, the grants, the names and the store disagree.

It only reports. The purge of expired trash deletes nothing unless the report is clean, so a part of the estate that was
not looked at must be said, and never counted as clean. The grants and the list of buckets are faked here.
"""

import hashlib
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from typing import Any
from uuid import uuid4

import boto3
import psycopg
import pyarrow as pa
import pytest
from lance_namespace import CreateNamespaceRequest, CreateTableRequest, LanceNamespace, ServiceUnavailableError, connect
from psycopg import sql
from pydantic import BaseModel, ConfigDict, SecretStr

from catalog.services import warehouses as wh_svc
from lakehouse.arrow_ipc import encode_arrow_stream
from lakehouse.governed import fga_reads
from lakehouse.naming import UUID_PROPERTY
from maintenance.core.config import MaintenanceSettings
from maintenance.services import reconcile as mod
from maintenance.services.purge import report_is_clean
from maintenance.services.reconcile import GrantCensusReader
from tests import seeding
from tests.postgres_fixtures import OpenedPool
from tests.postgres_server import PostgresDatabase


_PRIMARY_BUCKET = "lance-catalog"

#: When a bucket was made, unless the test makes it during the report. A young bucket may belong to a warehouse in the
#: making, so the report does not judge it.
_MADE_LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)

#: The estate's own warehouse, with which every name at the estate's own root begins.
ESTATE = "lance_catalog"

#: The categories that cannot be judged without the grants. A new category that reads the grants belongs here.
_FGA_DERIVED_CATEGORIES = {
    "ghost_projects",
    "ghost_warehouses",
    "ghost_tables",
    "ghost_namespaces",
    "unreferenced_projects",
    "untenanted_warehouses",
    "ungoverned_tables",
    "unlinked_objects",
}


class _FakeGrants:
    """The catalog's count of the grants on each object, which the report reads.

    `tuples` maps an object such as `project:acme` to its (user, relation) pairs. As in the catalog, a relation that is
    only bookkeeping is not counted as a grant.
    """

    def __init__(self, tuples: dict[str, list[tuple[str, str]]] | None = None, *, error: Exception | None = None) -> None:
        self.tuples = tuples or {}
        self.error = error

    def census(self) -> fga_reads.GrantCensus:
        if self.error is not None:
            raise self.error
        tenanted = {name.partition(":")[2] for name, pairs in self.tuples.items() if name.startswith("warehouse:") and "project" in dict(pairs).values()}
        parents: dict[str, list[str]] = {}
        named_by: dict[str, list[str]] = {}
        for name, pairs in self.tuples.items():
            for user, relation in pairs:
                if relation == "parent":
                    parents.setdefault(name, []).append(user)
                if relation == "child":
                    named_by.setdefault(user, []).append(name)
        counted = fga_reads.GrantCensus(tenanted_warehouses=tenanted, parents=parents, named_by=named_by)
        for name, pairs in sorted(self.tuples.items()):
            kind, _, key = name.partition(":")
            for _user, relation in pairs:
                if relation not in fga_reads.BOOKKEEPING_RELATIONS:
                    bucket = counted.counts_by_type.setdefault(kind, {})
                    bucket[key] = bucket.get(key, 0) + 1
        return counted


class _FakeS3:
    """An S3 client that can only list buckets. Any other call fails the test."""

    def __init__(self, buckets: list[str], *, error: Exception | None = None, truncated: bool = False, made_now: frozenset[str] = frozenset()) -> None:
        self.buckets = buckets
        self.error = error
        self.truncated = truncated
        self.made_now = made_now

    def list_buckets(self) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        body: dict[str, Any] = {
            "Buckets": [{"Name": name, "CreationDate": datetime.now(UTC) if name in self.made_now else _MADE_LONG_AGO} for name in self.buckets]
        }
        if self.truncated:
            body["ContinuationToken"] = "next-page"
        return body

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the reconciler called S3 {name}() — it is report-only")


def _settings(store_url: str) -> MaintenanceSettings:
    return MaintenanceSettings(s3_bucket=_PRIMARY_BUCKET, s3_endpoint=store_url, s3_access_key_id="unit", s3_secret_access_key=SecretStr("unit"))


class _Stores(BaseModel):
    """The database and the object store of an estate."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    maintenance: OpenedPool
    database_url: str
    store_url: str


@pytest.fixture
def stores(opened_maintenance_pool: OpenedPool, postgres_database: PostgresDatabase, moto_url: str) -> _Stores:
    return _Stores(maintenance=opened_maintenance_pool, database_url=postgres_database.url, store_url=moto_url)


class _Estate:
    """An estate without drift: a project, a warehouse with one namespace, and the grants on the project and warehouse."""

    def __init__(self, tmp_path: Path, stores: _Stores) -> None:
        self.stores = stores
        self.settings = _settings(stores.store_url)
        self.control_root = f"file://{tmp_path / 'control'}"
        self.namespace_root = f"file://{tmp_path / 'data'}"
        self.data = tmp_path / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        # The report reads the root of every warehouse, so the bucket must exist. Its name is random because moto keeps
        # its buckets for the whole process.
        self.bucket = f"bkt-a-{token_hex(4)}"
        boto3.client("s3", endpoint_url=stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1").create_bucket(
            Bucket=self.bucket
        )
        self.warehouse_root = f"s3://{self.bucket}"
        seeding.put_project(stores.database_url, {"id": "acme", "created_by": "alice"})
        seeding.put_warehouse(stores.database_url, {"id": "wh-a", "bucket": self.bucket, "project": "acme"})
        wh_svc.ensure_catalog_row(self.catalog(str(self.data)), ESTATE)
        warehouse = self.catalog(self.warehouse_root)
        wh_svc.ensure_catalog_row(warehouse, "wh-a")
        team = str(uuid4())
        warehouse.create_namespace(CreateNamespaceRequest(id=["wh-a", "team_ns"], properties={UUID_PROPERTY: team}))
        self.fga = _FakeGrants(
            {
                "project:acme": [("user:alice", "admin")],
                "warehouse:wh-a": [("user:alice", "owner"), ("project:acme", "project"), (f"namespace:{team}", "child")],
                f"namespace:{team}": [("warehouse:wh-a", "parent")],
            }
        )
        self.s3 = _FakeS3([_PRIMARY_BUCKET, self.bucket])

    def warehouse(self, warehouse_id: str, **fields: object) -> None:
        """Another warehouse of the project `acme`, with its bucket made and its own row in its catalog."""
        bucket = f"{warehouse_id}-{token_hex(4)}"
        boto3.client("s3", endpoint_url=self.stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1").create_bucket(
            Bucket=bucket
        )
        self.s3.buckets.append(bucket)
        seeding.put_warehouse(self.stores.database_url, {"id": warehouse_id, "bucket": bucket, "project": "acme", **fields})
        wh_svc.ensure_catalog_row(self.catalog(f"s3://{bucket}"), warehouse_id)

    def catalog(self, root: str) -> LanceNamespace:
        return connect("dir", {"root": root, **{f"storage.{key}": value for key, value in self.settings.storage_options().in_clear().items()}})

    def top_level_row(self, root: str, name: str, *, dataset: bool = False) -> None:
        """Creates a namespace at `root` that does not begin with the root's warehouse, which no door of the catalog does.

        Lance keeps a namespace as a row in `__manifest` and makes no directory for it. With `dataset`, a table is created
        instead, and that does make a directory.
        """
        ns = self.catalog(root)
        if not dataset:
            ns.create_namespace(CreateNamespaceRequest(id=[name], properties={UUID_PROPERTY: str(uuid4())}))
            return
        ns.create_table(CreateTableRequest(id=[name]), encode_arrow_stream(pa.table({"a": pa.array([1])})))

    def run(self, grants: GrantCensusReader | None = None, *, omit_grants: bool = False) -> mod.ReconcileReport:
        """Returns one drift report over the estate."""
        census = None if omit_grants else (grants or self.fga.census)
        return self.stores.maintenance.run(
            mod.reconcile,
            self.settings,
            census,
            control_root=self.control_root,
            namespace_root=self.namespace_root,
            bucket_client=self.s3,
        ).report


def test_a_fully_consistent_estate_reports_no_drift(stores: _Stores, tmp_path: Path) -> None:
    """Each category must appear as counted, unavailable or skipped, so that one nobody checked cannot pass for clean.

    This run reads no files in the store, so the two categories that need them are skipped.
    """
    report = _Estate(tmp_path, stores).run()
    # `total` leaves out the categories that do not hold up the purge.
    assert {category: count for category, count in report.counts.items() if count} == {}
    accounted = set(report.counts) | {u.category for u in report.unavailable} | {s.category for s in report.skipped}
    assert accounted == set(mod.CATEGORIES), f"unaccounted categories: {set(mod.CATEGORIES) - accounted}"
    assert report.unavailable == []
    assert sorted(s.category for s in report.skipped) == ["absent_datasets", "unregistered_datasets"]
    assert report.incomplete == []
    # The purge still has to wait for a report that did read the store.
    assert "walked no storage" in (report_is_clean(report) or "")


def test_ghost_warehouses_fires_on_a_warehouse_no_record_names(stores: _Stores, tmp_path: Path) -> None:
    """Somebody still holds a grant on a warehouse that is gone."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["warehouse:wh-vanished"] = [("user:alice", "owner")]

    report = estate.run()

    assert [g.fga_object for g in report.ghost_warehouses] == ["warehouse:wh-vanished"]


def test_unreferenced_projects_fires_on_a_record_with_no_tuples(stores: _Stores, tmp_path: Path) -> None:
    """Nobody administers the project, so nobody can delete it either. Its `admin_revision` gives nobody a right."""
    estate = _Estate(tmp_path, stores)
    seeding.put_project(estate.stores.database_url, {"id": "orphaned", "created_by": "gone"})
    estate.fga.tuples["project:orphaned"] = [("revision:3", "admin_revision")]
    report = estate.run()
    assert [p.id for p in report.unreferenced_projects] == ["orphaned"]


@pytest.mark.parametrize(
    ("names_the_edges", "found", "unavailable"),
    [
        pytest.param(True, [("wh-a", "acme")], [], id="the-census-names-the-edges"),
        pytest.param(False, [], ["untenanted_warehouses"], id="a-catalog-whose-census-does-not-name-them"),
    ],
)
def test_a_warehouse_that_lost_only_its_edge_to_its_project_is_named_and_stops_no_purge(
    names_the_edges: bool, found: list[tuple[str, str]], unavailable: list[str], stores: _Stores, tmp_path: Path
) -> None:
    """The warehouse keeps its owner and its project its admin, so it is no ghost and the project is not unreferenced.

    One whose delete is under way and one made after the census hold no edge in it either, and neither lost it.
    """
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["warehouse:wh-a"].remove(("project:acme", "project"))
    estate.fga.tuples["warehouse:wh-ending"] = [("user:alice", "owner")]
    estate.warehouse("wh-ending", deleting_by="alice")

    def census() -> fga_reads.GrantCensus:
        counted = estate.fga.census()
        estate.warehouse("wh-made")
        return counted if names_the_edges else counted.model_copy(update={"tenanted_warehouses": None})

    report = estate.run(census)

    assert [(w.id, w.project) for w in report.untenanted_warehouses] == found
    assert ([u.category for u in report.unavailable], report.total) == (unavailable, 0)
    assert "walked no storage" in (report_is_clean(report) or ""), "the purge waits only for the daily scan's walk"


def test_a_top_level_table_is_not_mistaken_for_an_unreachable_namespace(stores: _Stores, tmp_path: Path) -> None:
    """Both are rows in the same manifest, told apart by their type."""
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(str(estate.data), "orders", dataset=True)
    report = estate.run()
    assert report.unreachable_namespaces == []


def test_orphan_buckets_fires_on_a_bucket_no_warehouse_record_claims(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deleted warehouse leaves its bucket behind. The catalog's own bucket and those the installation names as the
    platform's belong to no warehouse and are not reported."""
    monkeypatch.setenv("MAINTENANCE_S3_PLATFORM_BUCKETS", "s3://extra-platform/")
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "extra-platform", "bkt-deleted-without-purge"])
    report = estate.run()
    assert [b.bucket for b in report.orphan_buckets] == ["bkt-deleted-without-purge"]


def test_an_openfga_outage_degrades_only_the_categories_that_needed_it(stores: _Stores, tmp_path: Path) -> None:
    """The other categories still find their drift."""
    estate = _Estate(tmp_path, stores)
    estate.fga.error = ServiceUnavailableError("openfga down")
    estate.top_level_row(str(estate.data), "legacy_ns")
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "bkt-orphan"])

    report = estate.run()
    assert {u.category for u in report.unavailable} == _FGA_DERIVED_CATEGORIES
    assert all("ServiceUnavailableError" in u.reason for u in report.unavailable)
    assert set(report.counts) == {"unreachable_namespaces", "orphan_buckets", "orphaned_trash"}
    assert [n.namespace for n in report.unreachable_namespaces] == ["legacy_ns"]
    assert [b.bucket for b in report.orphan_buckets] == ["bkt-orphan"]
    # `total` leaves out the categories that do not hold up the purge, so the counts are summed.
    assert sum(report.counts.values()) == 2


#: The categories that need both the grants and the project records. With both missing they must blame the same one.
_TUPLES_AND_PROJECTS = {"ghost_projects", "unreferenced_projects"}


@pytest.mark.parametrize(
    ("tuples_error", "reason"),
    [
        pytest.param("openfga: ServiceUnavailableError", "openfga: ServiceUnavailableError", id="both-down-names-one"),
        pytest.param(None, "registry: PermissionError", id="one-down-names-it"),
    ],
)
def test_categories_over_the_same_two_sources_report_the_same_reason(tuples_error: str | None, reason: str) -> None:
    sources = mod.Sources()
    sources.tuples_error = tuples_error
    sources.project_records_error = "registry: PermissionError"

    report = mod.build_report(sources, served={}, platform_buckets=set())

    reasons = {u.category: u.reason for u in report.unavailable if u.category in _TUPLES_AND_PROJECTS}
    assert reasons == dict.fromkeys(_TUPLES_AND_PROJECTS, reason)


def test_a_dead_bucket_listing_degrades_only_orphan_buckets(stores: _Stores, tmp_path: Path) -> None:
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([], error=PermissionError("ListBuckets forbidden"))
    report = estate.run()
    assert [u.category for u in report.unavailable] == ["orphan_buckets"]
    assert "PermissionError" in report.unavailable[0].reason
    assert "orphan_buckets" not in report.counts
    assert set(report.counts) == set(mod.CATEGORIES) - {"orphan_buckets", "unregistered_datasets", "absent_datasets"}


def test_unreadable_table_rows_degrade_only_the_categories_that_read_them(stores: _Stores, tmp_path: Path) -> None:
    """Without the rows of tables and namespaces every grant on one would look like a ghost, and drift repair would revoke
    it."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["table:wh-a$team_ns$dropped"] = [("user:alice", "owner")]
    with psycopg.connect(stores.database_url, autocommit=True) as superuser:
        superuser.execute("REVOKE SELECT ON rask.governed_objects FROM rask_maintenance")

    report = estate.run()

    assert {u.category for u in report.unavailable} == {"ghost_namespaces", "ghost_tables", "orphaned_trash", "ungoverned_tables", "unlinked_objects"}
    assert all("governed_objects" in u.reason for u in report.unavailable)
    assert (report.ghost_tables, "ghost_tables" in report.counts) == ([], False)


def test_no_scan_is_capped_silently(tmp_path: Path, stores: _Stores) -> None:
    """The store returned only the first page of its buckets."""
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket], truncated=True)

    report = estate.run()

    reasons = {scan.source: scan.reason for scan in report.incomplete}
    assert "storage:buckets" in reasons and "ONE PAGE" in reasons["storage:buckets"]
    assert set(report.counts) == set(mod.CATEGORIES) - {"unregistered_datasets", "absent_datasets"}


def test_a_root_with_nothing_on_it_yet_is_not_a_crash(stores: _Stores, tmp_path: Path) -> None:
    """A new installation runs the report before anybody has made a table."""
    report = stores.maintenance.run(
        mod.reconcile,
        _settings(stores.store_url),
        _FakeGrants().census,
        control_root=f"file://{tmp_path / 'nothing-here'}",
        namespace_root=f"file://{tmp_path / 'nothing-here'}",
        bucket_client=_FakeS3([]),
    ).report
    assert (report.total, report.unavailable, report.incomplete) == (0, [], [])


def test_an_unwired_grant_census_is_reported_not_assumed_clean(stores: _Stores, tmp_path: Path) -> None:
    """The report runs without any way to read the grants, so it cannot know whether there are ghosts."""
    estate = _Estate(tmp_path, stores)
    report = estate.run(omit_grants=True)
    assert {u.category for u in report.unavailable} == _FGA_DERIVED_CATEGORIES
    assert all("no grant census" in u.reason for u in report.unavailable)


def _fingerprint(estate: _Estate) -> dict[str, dict[str, str]]:
    """Returns a hash of every file and object of the estate, and every row in the catalog's database but the report's own counts."""
    s3 = boto3.client("s3", endpoint_url=estate.stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1")
    keys = [entry["Key"] for entry in s3.list_objects_v2(Bucket=estate.bucket)["Contents"]]
    with psycopg.connect(estate.stores.database_url) as superuser:
        tables = [name for (name,) in superuser.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'rask' AND tablename <> 'drift_counts'")]
        rows = {name: str(superuser.execute(sql.SQL("SELECT t::text FROM {} t ORDER BY 1").format(sql.Identifier("rask", name))).fetchall()) for name in tables}
    return {
        "data": {str(p.relative_to(estate.data)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(estate.data.rglob("*")) if p.is_file()},
        "bucket": {key: hashlib.sha256(s3.get_object(Bucket=estate.bucket, Key=key)["Body"].read()).hexdigest() for key in keys},
        "rows": rows,
    }


def test_a_full_run_changes_nothing_but_its_own_counts(stores: _Stores, tmp_path: Path) -> None:
    """The estate has drift that a report could be tempted to repair."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["project:phantom"] = [("user:mallory", "admin")]
    estate.top_level_row(str(estate.data), "legacy_ns")
    seeding.put_project(estate.stores.database_url, {"id": "orphaned", "created_by": "gone"})
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "bkt-orphan"])

    before = _fingerprint(estate)
    report = estate.run()
    after = _fingerprint(estate)

    assert sum(report.counts.values()) == 4, "the fixture must actually BE drifted, or 'nothing changed' proves nothing"
    assert after == before


def _settings_for_scan(tmp_path: Path) -> MaintenanceSettings:
    return MaintenanceSettings.model_validate(
        {
            "s3_endpoint": "",
            "s3_access_key_id": "x",
            "s3_secret_access_key": "x",
            "s3_bucket": "configured-bucket",
            "control_root": f"file://{tmp_path}",
        }
    )


def test_a_registry_only_bucket_is_scanned(tmp_path: Path) -> None:
    """A warehouse made through the catalog is in no configured list of buckets."""
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records = [
        seeding.warehouse({"id": "acme-wh", "bucket": "acme-bucket", "project": "acme"}),
        seeding.warehouse({"id": "beta-wh", "bucket": "beta-bucket", "project": "beta"}),
        # A report changes nothing, so it looks into a deactivated warehouse too.
        seeding.warehouse({"id": "gone-wh", "bucket": "gone-bucket", "project": "gone", "status": "deactivated"}),
    ]

    buckets = mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources)

    assert buckets[0] == "configured-bucket"
    assert set(buckets) == {"configured-bucket", "acme-bucket", "beta-bucket", "gone-bucket"}
    assert report.incomplete == []


def test_an_unreadable_registry_is_reported_not_silently_narrowed(tmp_path: Path) -> None:
    """Only the configured bucket can be read then, and a count of zero would seem to speak for all of them."""
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records_error = "control root unreachable"

    buckets = mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources)

    assert buckets == ["configured-bucket"]
    assert [i.source for i in report.incomplete] == ["registry:warehouses"]
    assert "UNSCANNED" in report.incomplete[0].reason
    assert "control root unreachable" in report.incomplete[0].reason


def test_a_registry_bucket_that_duplicates_the_configured_one_is_not_scanned_twice(tmp_path: Path) -> None:
    """Every finding would be reported twice."""
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records = [seeding.warehouse({"id": "w", "bucket": "configured-bucket", "project": "p"})]

    assert mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources) == ["configured-bucket"]


def test_a_row_on_a_warehouse_root_that_names_another_warehouse_is_found(stores: _Stores, tmp_path: Path) -> None:
    """Each warehouse keeps its names in its own bucket, so the report has to read every one and say where a name lies.

    The estate's own warehouse is in its place at the estate's root and out of place in another warehouse's bucket.
    """
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(estate.warehouse_root, "stray_tenant_ns")
    estate.top_level_row(estate.warehouse_root, ESTATE)

    report = estate.run()

    found = [(u.namespace, u.root) for u in report.unreachable_namespaces]
    assert found == [(ESTATE, estate.warehouse_root), ("stray_tenant_ns", estate.warehouse_root)]


def test_one_unreadable_warehouse_root_does_not_blind_the_whole_scan(stores: _Stores, tmp_path: Path) -> None:
    """One warehouse with a damaged manifest must not hide what the report finds in the others."""
    estate = _Estate(tmp_path, stores)
    gone = f"bkt-gone-{token_hex(4)}"
    store = boto3.client("s3", endpoint_url=stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1")
    store.create_bucket(Bucket=gone)
    store.put_object(Bucket=gone, Key="__manifest/_versions/1.manifest", Body=b"not a Lance manifest")
    seeding.put_warehouse(estate.stores.database_url, {"id": "wh-gone", "bucket": gone, "project": "acme"})
    estate.top_level_row(estate.warehouse_root, "still_found")

    report = estate.run()

    assert "unreachable_namespaces" not in {u.category for u in report.unavailable}
    assert [u.namespace for u in report.unreachable_namespaces] == ["still_found"]
    assert any(i.source == f"catalog:namespaces:s3://{gone}" for i in report.incomplete), f"the unreadable root was not reported: {report.incomplete}"


def _a_namespace_with_no_uuid(estate: _Estate) -> None:
    # Such a namespace makes `ghost_namespaces` and `unlinked_objects` unavailable.
    estate.catalog(str(estate.data)).create_namespace(CreateNamespaceRequest(id=["legacy_ns", "unnamed"]))


def _grants_and_trash_that_disagree(estate: _Estate) -> None:
    for kind in ("table", "namespace"):
        estate.fga.tuples[f"{kind}:{uuid4()}"] = [("user:alice", "owner")]
    estate.catalog(estate.warehouse_root).create_table(
        CreateTableRequest(id=["wh-a", "team_ns", "ungranted"]), encode_arrow_stream(pa.table({"a": pa.array([1])}))
    )
    seeding.put_trash(estate.stores.database_url, str(uuid4()), name="wh-gone$ns$t", location="s3://bkt-no-warehouse-claims/t")


@pytest.mark.parametrize(
    ("stage", "found", "unavailable"),
    [
        pytest.param(_a_namespace_with_no_uuid, set(), ["ghost_namespaces", "unlinked_objects"], id="a-namespace-grants-cannot-be-judged-for"),
        pytest.param(
            _grants_and_trash_that_disagree,
            {"ghost_tables", "ghost_namespaces", "ungoverned_tables", "orphaned_trash"},
            [],
            id="grants-and-trash-that-disagree-with-the-tables",
        ),
    ],
)
def test_a_finding_that_changes_no_purged_bytes_is_reported_but_does_not_gate_the_purge(
    stores: _Stores, tmp_path: Path, stage: Callable[[_Estate], None], found: set[str], unavailable: list[str]
) -> None:
    """Drift that cannot change which bytes the purge deletes is counted and named, and the purge still runs. Some of it
    no request can clear, so counting it against the purge would stop the purge for good."""
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(str(estate.data), "legacy_ns")
    stage(estate)

    report = estate.run()

    assert [u.category for u in report.unavailable] == unavailable, report.unavailable
    assert {category: count for category, count in report.counts.items() if count} == dict.fromkeys(found | {"unreachable_namespaces"}, 1)
    assert [n.namespace for n in report.unreachable_namespaces] == ["legacy_ns"]
    walked = report.model_copy(update={"skipped": []})
    assert (report.total, report_is_clean(walked)) == (0, None)


def test_a_category_with_a_door_still_gates(stores: _Stores, tmp_path: Path) -> None:
    """Somebody can revoke the grants of a ghost project, so the purge waits until that is done."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["project:ghosty"] = [("user:mallory", "admin")]
    report = estate.run()

    assert report.counts["ghost_projects"] == 1
    assert report.total == 1, "a clearable category must still gate"
    assert report_is_clean(report) is not None


#: How long an open create waits for the report to wait for it. Then it commits anyway, and the test fails.
_HOLD_SECONDS = 10.0


class _MidSweep:
    """Writes to the estate while the report runs, in the order the catalog's doors write."""

    def __init__(self, estate: _Estate) -> None:
        self.estate = estate
        self.open: list[psycopg.Connection] = []
        self.committers: list[threading.Thread] = []
        #: The creates that committed without the report having waited for them.
        self.committed_unwaited: list[str] = []

    def project_being_created(self, project_id: str) -> psycopg.Connection:
        """Writes a project's row and its grant, and returns the row's transaction still open."""
        connection = seeding.project_being_created(self.estate.stores.database_url, {"id": project_id, "created_by": "bob"})
        self.open.append(connection)
        self.estate.fga.tuples[f"project:{project_id}"] = [("user:bob", "admin")]
        return connection

    def commit_once_the_report_waits(self, connection: psycopg.Connection) -> None:
        """Commits `connection` from another thread once the report waits for it, or notes that it never did.

        The report starts its wait with a short transaction of its own, the first one after the create's. So once the
        server has completed a transaction newer than the create's, the report is waiting.
        """
        open_id = int((connection.execute("SELECT pg_current_xact_id()::text::bigint").fetchone() or (0,))[0])

        def commit() -> None:
            deadline = time.monotonic() + _HOLD_SECONDS
            with psycopg.connect(self.estate.stores.database_url, autocommit=True) as watcher:
                completed = "SELECT pg_snapshot_xmax(pg_current_snapshot())::text::bigint"
                while int((watcher.execute(completed).fetchone() or (0,))[0]) <= open_id + 1:
                    if time.monotonic() > deadline:
                        self.committed_unwaited.append(f"the create holding transaction {open_id}")
                        break
                    time.sleep(0.005)
            connection.commit()

        self.committers.append(threading.Thread(target=commit))
        self.committers[-1].start()

    def table_row(self, name: str, location: str) -> str:
        """Writes a table's row and returns its uuid."""
        table_uuid = str(uuid4())
        seeding.put_table(self.estate.stores.database_url, table_uuid, name=name, location=location)
        return table_uuid

    def end(self) -> None:
        for committer in self.committers:
            committer.join()
        for connection in self.open:
            connection.close()


def _a_project_whose_row_commits_after_its_grant_is_read(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    def census() -> fga_reads.GrantCensus:
        sweep.commit_once_the_report_waits(sweep.project_being_created("late"))
        return sweep.estate.fga.census()

    return census


def _a_create_that_outlives_the_wait(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    sweep.estate.settings = sweep.estate.settings.model_copy(update={"catalog_request_deadline_s": 0.3})

    def census() -> fga_reads.GrantCensus:
        sweep.project_being_created("late")
        return sweep.estate.fga.census()

    return census


def _a_project_created_after_the_census(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    def census() -> fga_reads.GrantCensus:
        counted = sweep.estate.fga.census()
        seeding.put_project(sweep.estate.stores.database_url, {"id": "fresh", "created_by": "bob"})
        return counted

    return census


def _a_table_granted_before_its_manifest_names_it(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    table_uuid = sweep.table_row("wh-a$team_ns$arriving", f"{sweep.estate.warehouse_root}/arriving")
    sweep.estate.fga.tuples[f"table:{table_uuid}"] = [("user:bob", "owner")]
    return sweep.estate.fga.census


def _a_table_created_after_the_census(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    def census() -> fga_reads.GrantCensus:
        counted = sweep.estate.fga.census()
        made = sweep.estate.catalog(sweep.estate.warehouse_root).create_table(
            CreateTableRequest(id=["wh-a", "team_ns", "fresh"]), encode_arrow_stream(pa.table({"a": pa.array([1])}))
        )
        sweep.table_row("wh-a$team_ns$fresh", str(made.location))
        return counted

    return census


def _a_bucket_provisioned_before_its_warehouse_row(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    sweep.estate.s3 = _FakeS3([_PRIMARY_BUCKET, sweep.estate.bucket, "bkt-provisioned"], made_now=frozenset({"bkt-provisioned"}))
    return sweep.estate.fga.census


def _a_warehouse_removed_after_its_root_was_read(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    sweep.estate.s3 = _FakeS3([_PRIMARY_BUCKET])

    def census() -> fga_reads.GrantCensus:
        with psycopg.connect(sweep.estate.stores.database_url, autocommit=True) as superuser:
            superuser.execute("DELETE FROM rask.warehouses WHERE id = 'wh-a'")
        return sweep.estate.fga.census()

    return census


def _a_bucket_made_for_a_warehouse_whose_row_stands(sweep: _MidSweep) -> Callable[[], fga_reads.GrantCensus]:
    sweep.estate.s3 = _FakeS3([_PRIMARY_BUCKET, sweep.estate.bucket], made_now=frozenset({sweep.estate.bucket}))
    return sweep.estate.fga.census


def _named(report: mod.ReconcileReport) -> dict[str, list[str]]:
    return {
        "ghost_projects": [g.id for g in report.ghost_projects],
        "unreferenced_projects": [p.id for p in report.unreferenced_projects],
        "ghost_tables": [g.id for g in report.ghost_tables],
        "ungoverned_tables": [t.table for t in report.ungoverned_tables],
        "unreachable_namespaces": [n.namespace for n in report.unreachable_namespaces],
        "orphan_buckets": [b.bucket for b in report.orphan_buckets],
        "unavailable": sorted(u.category for u in report.unavailable),
        "incomplete": sorted(s.source for s in report.incomplete),
    }


_NOTHING: dict[str, list[str]] = {
    "ghost_projects": [],
    "unreferenced_projects": [],
    "ghost_tables": [],
    "ungoverned_tables": [],
    "unreachable_namespaces": [],
    "orphan_buckets": [],
    "unavailable": [],
    "incomplete": [],
}


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        pytest.param(_a_project_whose_row_commits_after_its_grant_is_read, _NOTHING, id="a-project-whose-row-commits-after-its-grant-is-read"),
        pytest.param(_a_project_created_after_the_census, _NOTHING, id="a-project-created-after-the-census"),
        pytest.param(_a_table_granted_before_its_manifest_names_it, _NOTHING, id="a-table-granted-before-its-manifest-names-it"),
        pytest.param(_a_table_created_after_the_census, _NOTHING, id="a-table-created-after-the-census"),
        pytest.param(_a_bucket_provisioned_before_its_warehouse_row, {**_NOTHING, "incomplete": ["storage:buckets"]}, id="a-bucket-provisioned-before-its-row"),
        pytest.param(_a_bucket_made_for_a_warehouse_whose_row_stands, _NOTHING, id="a-young-bucket-its-row-claims"),
        pytest.param(_a_warehouse_removed_after_its_root_was_read, _NOTHING, id="a-warehouse-removed-after-its-root-was-read"),
        pytest.param(
            _a_create_that_outlives_the_wait,
            {
                **_NOTHING,
                "unavailable": [
                    "ghost_namespaces",
                    "ghost_projects",
                    "ghost_tables",
                    "ghost_warehouses",
                    "orphan_buckets",
                    "orphaned_trash",
                    "ungoverned_tables",
                    "unlinked_objects",
                    "unreferenced_projects",
                    "untenanted_warehouses",
                ],
            },
            id="a-create-that-outlives-the-wait",
        ),
    ],
)
def test_a_record_written_during_a_sweep_is_never_treated_as_missing(
    stage: Callable[[_MidSweep], Callable[[], fga_reads.GrantCensus]], expected: dict[str, list[str]], stores: _Stores, tmp_path: Path
) -> None:
    """The report reads one store after another, so it can see half of what a create or a delete is writing.

    A project's grant is there before its row is committed, a table's grant before the manifest names the table, and a
    warehouse's bucket before its row. None of that is drift. Where the report cannot wait for a create to finish, it
    calls the categories unavailable.
    """
    sweep = _MidSweep(_Estate(tmp_path, stores))
    try:
        census = stage(sweep)
        report = sweep.estate.run(census)
    finally:
        sweep.end()

    assert (_named(report), sweep.committed_unwaited) == (expected, [])
