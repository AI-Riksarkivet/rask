"""The cross-store reconciler — REPORT ONLY (unit).

The estate is built with the CATALOG's own registry writers against a local filesystem control root
(``file://{tmp_path}``, exactly as ``services/catalog/tests/test_warehouses.py`` does), so these tests prove the
reconciler reads what the catalog actually writes rather than a copy of the layout that could drift.
OpenFGA and S3 are faked at the seam the reconciler uses: the catalog's grant census, which maintenance reads in place of
OpenFGA ([[XC-084]]), and ``list_buckets``.

REPORT ONLY is asserted MECHANICALLY, not by comment: :func:`test_a_full_run_leaves_every_store_byte_identical`
snapshots the control root before and after a run and drives it with stores whose write paths raise.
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

#: When every bucket a case does not make mid-sweep was made: long before any create a sweep could overlap.
_MADE_LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)

#: The estate's own warehouse: the first segment of every name its own root holds.
ESTATE = "lance_catalog"

#: The categories whose answer comes (wholly or partly) from OpenFGA — so an FGA outage must degrade
#: EXACTLY these and nothing else. Kept as one named set rather than repeated literals: a new
#: authz-derived category that forgets to degrade is the failure this pins, and a hand-copied literal
#: in two tests is how that gets "fixed" by editing the expectation instead of the code.
_FGA_DERIVED_CATEGORIES = {
    "ghost_projects",
    "ghost_warehouses",
    "ghost_tables",
    "ghost_namespaces",
    "unreferenced_projects",
    "ungoverned_tables",
}


# --------------------------------------------------------------------------- #
# fixtures: a real registry on a file:// control root + faked FGA/S3 stores
# --------------------------------------------------------------------------- #


class _FakeGrants:
    """The catalog's grant census as the reconciler reads it (``GET /management/v1/grants/census``), built from tuples
    keyed by full object (``"project:acme"`` to its (user, relation) pairs) and counted as the catalog counts them:
    bookkeeping relations are no grant. It can fail, the answer the report must survive without lying. The deployment's own objects are not in it, since the catalog counts without them.
    """

    def __init__(self, tuples: dict[str, list[tuple[str, str]]] | None = None, *, error: Exception | None = None) -> None:
        self.tuples = tuples or {}
        self.error = error

    def census(self) -> fga_reads.GrantCensus:
        if self.error is not None:
            raise self.error
        counted = fga_reads.GrantCensus()
        for name, pairs in sorted(self.tuples.items()):
            kind, _, key = name.partition(":")
            for _user, relation in pairs:
                if relation not in fga_reads.BOOKKEEPING_RELATIONS:
                    bucket = counted.counts_by_type.setdefault(kind, {})
                    bucket[key] = bucket.get(key, 0) + 1
        return counted


class _FakeS3:
    """The bucket-listing half of an S3 client. Every write verb raises: a report that touches object
    storage is a defect, and this makes it a FAILURE rather than a silent success."""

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
    """What an estate is kept in besides its local roots: the catalog's database, which maintenance reads the project and
    warehouse registries from on its own pool, and the object store each warehouse's bucket is on."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    maintenance: OpenedPool
    database_url: str
    store_url: str


@pytest.fixture
def stores(opened_maintenance_pool: OpenedPool, postgres_database: PostgresDatabase, moto_url: str) -> _Stores:
    return _Stores(maintenance=opened_maintenance_pool, database_url=postgres_database.url, store_url=moto_url)


class _Estate:
    """A consistent estate: one project, one warehouse holding one namespace, and the tuples for both."""

    def __init__(self, tmp_path: Path, stores: _Stores) -> None:
        self.stores = stores
        self.settings = _settings(stores.store_url)
        self.control_root = f"file://{tmp_path / 'control'}"
        self.namespace_root = f"file://{tmp_path / 'data'}"
        self.data = tmp_path / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        # The warehouse's names are served from its bucket's root, on a store the reconciler's credentials open: the
        # reconciler scans every warehouse's root for top-level rows, so a root nothing backs reports an unreadable root
        # that says nothing about the estate under test. A bucket of its own, since moto's backends are process-global.
        self.bucket = f"bkt-a-{token_hex(4)}"
        boto3.client("s3", endpoint_url=stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1").create_bucket(
            Bucket=self.bucket
        )
        self.warehouse_root = f"s3://{self.bucket}"
        seeding.put_project(stores.database_url, {"id": "acme", "created_by": "alice"})
        seeding.put_warehouse(stores.database_url, {"id": "wh-a", "bucket": self.bucket, "project": "acme"})
        # Each catalog holds its warehouse's own row, the estate's under its own id, and every name beneath begins with it.
        wh_svc.ensure_catalog_row(self.catalog(str(self.data)), ESTATE)
        warehouse = self.catalog(self.warehouse_root)
        wh_svc.ensure_catalog_row(warehouse, "wh-a")
        warehouse.create_namespace(CreateNamespaceRequest(id=["wh-a", "team_ns"], properties={UUID_PROPERTY: str(uuid4())}))
        self.fga = _FakeGrants(
            {
                "project:acme": [("user:alice", "admin")],
                "warehouse:wh-a": [("user:alice", "owner"), ("project:acme", "project")],
            }
        )
        self.s3 = _FakeS3([_PRIMARY_BUCKET, self.bucket])

    def catalog(self, root: str) -> LanceNamespace:
        """The directory catalog at ``root``, opened with the store options maintenance holds."""
        return connect("dir", {"root": root, **{f"storage.{key}": value for key, value in self.settings.storage_options().in_clear().items()}})

    def top_level_row(self, root: str, name: str, *, dataset: bool = False) -> None:
        """Record a top-level namespace row ``name`` on ``root`` through the CATALOG'S OWN BACKEND —
        ``lance_namespace.connect("dir", …)``, the impl the chart runs (``LANCE_REST_IMPL=dir``).

        Not ``mkdir``. A namespace is NOT a directory on this impl: ``create_namespace`` writes a row in
        ``__manifest`` and touches nothing else, while a table lands flat at the root as
        ``<uuid>_<ns>$<table>/``. A fixture that hand-builds directories would let a reconciler that
        scans prefixes pass here and find nothing at all on a real estate — the exact failure this file
        is supposed to gate. No door makes such a row, since every name begins with its root's warehouse: it is the
        drift `unreachable_namespaces` reports. With ``dataset`` a real top-level TABLE is created instead, which is the
        thing a prefix scan mistakes for a namespace.
        """
        ns = self.catalog(root)
        if not dataset:
            ns.create_namespace(CreateNamespaceRequest(id=[name], properties={UUID_PROPERTY: str(uuid4())}))
            return
        ns.create_table(CreateTableRequest(id=[name]), encode_arrow_stream(pa.table({"a": pa.array([1])})))

    def run(self, grants: GrantCensusReader | None = None, *, omit_grants: bool = False) -> mod.ReconcileReport:
        """One drift report over the estate, on the loop maintenance's pool runs on, as the worker runs the audit's."""
        census = None if omit_grants else (grants or self.fga.census)
        return self.stores.maintenance.run(
            mod.reconcile,
            self.settings,
            census,
            control_root=self.control_root,
            namespace_root=self.namespace_root,
            bucket_client=self.s3,
        ).report


# --------------------------------------------------------------------------- #
# the baseline: a consistent estate has nothing to say
# --------------------------------------------------------------------------- #


def test_a_fully_consistent_estate_reports_no_drift(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every store agrees → every category is CHECKED and empty. The counts carry all six names, so
    "clean" is provable rather than inferred from a report that simply said nothing."""
    report = _Estate(tmp_path, stores).run()
    assert report.total == 0
    # The real invariant is that no category goes MISSING: each is counted, unavailable, or skipped.
    # The storage walk's two categories are skipped on a run that walks no storage (the hourly audit), and a
    # category silently absent from all three lists is the failure this guards.
    accounted = set(report.counts) | {u.category for u in report.unavailable} | {s.category for s in report.skipped}
    assert accounted == set(mod.CATEGORIES), f"unaccounted categories: {set(mod.CATEGORIES) - accounted}"
    assert report.unavailable == []
    assert sorted(s.category for s in report.skipped) == ["absent_datasets", "unregistered_datasets"]
    assert report.incomplete == []
    # Clean in every category it checked, and still no licence to purge: it listed no bucket.
    assert "walked no storage" in (report_is_clean(report) or "")


# --------------------------------------------------------------------------- #
# 1 + 2 — ghost tenants: authz for something the registry never heard of
# --------------------------------------------------------------------------- #


def test_ghost_warehouses_fires_on_a_warehouse_no_record_names(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A warehouse holding grants that no registry record names is a ghost. The deployment's own default warehouse and
    the estate root hold grants and no record BY DESIGN, and the catalog's census counts without them."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["warehouse:wh-vanished"] = [("user:alice", "owner")]

    report = estate.run()

    assert [g.fga_object for g in report.ghost_warehouses] == ["warehouse:wh-vanished"]


# --------------------------------------------------------------------------- #
# 3 — unreferenced projects: a tenant nobody can administer, hence nobody can delete
# --------------------------------------------------------------------------- #


def test_unreferenced_projects_fires_on_a_record_with_no_tuples(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mirror image of a ghost, and just as undeletable: the record exists, so every door 404s no
    one — but no tuple grants anyone `can_administer`, so the delete door can never be passed either.

    Its admin revision ([[LH-434]]) is bookkeeping and grants no one anything, so it does not count."""
    estate = _Estate(tmp_path, stores)
    seeding.put_project(estate.stores.database_url, {"id": "orphaned", "created_by": "gone"})
    estate.fga.tuples["project:orphaned"] = [("revision:3", "admin_revision")]
    report = estate.run()
    assert [p.id for p in report.unreferenced_projects] == ["orphaned"]
    assert [p.id for p in mod._unreferenced_projects({"acme"}, {"acme": 1})] == []  # ...and silent when tuples exist


# --------------------------------------------------------------------------- #
# 4 — unreachable namespaces: a top-level row its root's warehouses do not name
# --------------------------------------------------------------------------- #


def test_a_top_level_table_is_not_mistaken_for_an_unreachable_namespace(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A top-level TABLE is what the catalog lays out as a root directory, and it is no namespace row. The manifest's
    `object_type` tells them apart; a scan keying on the directory would report every root-level table forever."""
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(str(estate.data), "orders", dataset=True)
    report = estate.run()
    assert report.unreachable_namespaces == []


# --------------------------------------------------------------------------- #
# 5 — orphan buckets: bytes that outlived the record naming them
# --------------------------------------------------------------------------- #


def test_orphan_buckets_fires_on_a_bucket_no_warehouse_record_claims(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A warehouse delete removes the record; the bucket survives unless someone asked to purge it.
    The claimed bucket, the platform's own primary bucket and a bucket the chart declares as the platform's
    (`MAINTENANCE_S3_PLATFORM_BUCKETS`: infrastructure no warehouse record will ever claim) stay silent."""
    monkeypatch.setenv("MAINTENANCE_S3_PLATFORM_BUCKETS", "s3://extra-platform/")
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "extra-platform", "bkt-deleted-without-purge"])
    report = estate.run()
    assert [b.bucket for b in report.orphan_buckets] == ["bkt-deleted-without-purge"]


# --------------------------------------------------------------------------- #
# degradation + honesty about partial scans
# --------------------------------------------------------------------------- #


def test_an_openfga_outage_degrades_only_the_categories_that_needed_it(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A drift report that 500s on one bad store tells you nothing about the other categories. FGA down
    → EVERY authz-derived category reports UNAVAILABLE **with the reason**, and the storage-only ones
    still find their drift. Stated as "the categories that read FGA" rather than a hand-kept list, so
    adding a category cannot leave it silently unasserted."""
    estate = _Estate(tmp_path, stores)
    estate.fga.error = ServiceUnavailableError("openfga down")
    estate.top_level_row(str(estate.data), "legacy_ns")
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "bkt-orphan"])

    report = estate.run()
    assert {u.category for u in report.unavailable} == _FGA_DERIVED_CATEGORIES
    assert all("ServiceUnavailableError" in u.reason for u in report.unavailable)
    # The storage-only categories this fixture exercises. The walk's two are skipped for a reason of their
    # own rather than an FGA one, which is why this cannot simply be `CATEGORIES - _FGA_DERIVED`. The
    # DERIVED claim in the docstring is about the unavailable set above.
    assert set(report.counts) == {"unreachable_namespaces", "orphan_buckets", "orphaned_trash"}
    assert [n.namespace for n in report.unreachable_namespaces] == ["legacy_ns"]
    assert [b.bucket for b in report.orphan_buckets] == ["bkt-orphan"]
    # Asserted on COUNTS, not on `total`. Since T8, `total` is the purge GATE and excludes the two
    # doorless categories, so it is not a drift count — every category is still counted and named here.
    assert sum(report.counts.values()) == 2


#: The categories whose answer is derived from BOTH the FGA tuple scan and the project registry. MAINT-10:
#: one outage, one explanation. `_first` returns the first NON-EMPTY reason in argument order, so the order
#: each category lists the pair in decides which store it blames when both are down.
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


def test_a_dead_bucket_listing_degrades_only_orphan_buckets(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The symmetric case from the other side: object storage forbidden, authz and the registries fine."""
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([], error=PermissionError("ListBuckets forbidden"))
    report = estate.run()
    assert [u.category for u in report.unavailable] == ["orphan_buckets"]
    assert "PermissionError" in report.unavailable[0].reason
    assert "orphan_buckets" not in report.counts
    assert set(report.counts) == set(mod.CATEGORIES) - {"orphan_buckets", "unregistered_datasets", "absent_datasets"}


def test_unreadable_table_rows_degrade_only_the_categories_that_read_them(stores: _Stores, tmp_path: Path) -> None:
    """A table's row, the trash among them, is what tells its grants apart from a ghost's ([[LH-516]], [[LH-524]]), and
    what maps a table the manifest names to the uuid its grants are on; a namespace's row keeps a trashed namespace's
    grants ([[LH-635]]). With the rows unreadable (here maintenance's grant on their table revoked), `ghost_tables`,
    `ghost_namespaces` and `ungoverned_tables` report UNAVAILABLE beside `orphaned_trash` rather than naming every grant a
    ghost for drift repair to revoke, or every table ungoverned."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["table:wh-a$team_ns$dropped"] = [("user:alice", "owner")]
    with psycopg.connect(stores.database_url, autocommit=True) as superuser:
        superuser.execute("REVOKE SELECT ON rask.governed_objects FROM rask_maintenance")

    report = estate.run()

    assert {u.category for u in report.unavailable} == {"ghost_namespaces", "ghost_tables", "orphaned_trash", "ungoverned_tables"}
    assert all("governed_objects" in u.reason for u in report.unavailable)
    assert (report.ghost_tables, "ghost_tables" in report.counts) == ([], False)


def test_no_scan_is_capped_silently(tmp_path: Path, stores: _Stores) -> None:
    """A truncated scan that reads as "all clear" is worse than no scan. A paginated bucket listing lands in
    `incomplete`, while the categories built on it still report what they DID see."""
    estate = _Estate(tmp_path, stores)
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket], truncated=True)

    report = estate.run()

    reasons = {scan.source: scan.reason for scan in report.incomplete}
    assert "storage:buckets" in reasons and "ONE PAGE" in reasons["storage:buckets"]
    # ...and the run is still a full report, not a failure: every category was reached.
    assert set(report.counts) == set(mod.CATEGORIES) - {"unregistered_datasets", "absent_datasets"}


def test_a_missing_control_root_is_not_a_crash(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A control root with nothing on it yet (a fresh estate) lists as empty, not as an error — the
    reconciler must be safe to schedule from day one."""
    report = stores.maintenance.run(
        mod.reconcile,
        _settings(stores.store_url),
        _FakeGrants().census,
        control_root=f"file://{tmp_path / 'nothing-here'}",
        namespace_root=f"file://{tmp_path / 'nothing-here'}",
        bucket_client=_FakeS3([]),
    ).report
    assert report.total == 0
    assert report.unavailable == []


def test_an_unwired_grant_census_is_reported_not_assumed_clean(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`grants=None` is a scan that cannot run, NOT an estate with no ghosts. Silently empty authz
    categories would let a report certify an estate it never looked at."""
    estate = _Estate(tmp_path, stores)
    report = estate.run(omit_grants=True)
    assert {u.category for u in report.unavailable} == _FGA_DERIVED_CATEGORIES
    assert all("no grant census" in u.reason for u in report.unavailable)


# --------------------------------------------------------------------------- #
# the report-only guarantee, asserted mechanically
# --------------------------------------------------------------------------- #


def _tree_fingerprint(root: Path) -> dict[str, str]:
    """Every file under ``root`` by relative path → a hash of its bytes."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def test_a_full_run_leaves_every_store_byte_identical(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The behavioural half of the same guarantee, on a DRIFTED estate (the state a reclaimer would be
    tempted to fix): the control root and the data root come out byte-identical, and the FGA/S3 doubles
    raise on every write verb, so a mutation is a failure rather than an unnoticed success."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["project:phantom"] = [("user:mallory", "admin")]
    estate.top_level_row(str(estate.data), "legacy_ns")
    seeding.put_project(estate.stores.database_url, {"id": "orphaned", "created_by": "gone"})
    estate.s3 = _FakeS3([_PRIMARY_BUCKET, estate.bucket, "bkt-orphan"])

    before = {name: _tree_fingerprint(tmp_path / name) for name in ("control", "data")}
    report = estate.run()
    after = {name: _tree_fingerprint(tmp_path / name) for name in ("control", "data")}

    # COUNTS, not `total`: since T8 the total is the purge gate and omits the doorless categories, so
    # it would understate how drifted this fixture is — and the point here is that it IS drifted.
    assert sum(report.counts.values()) == 4, "the fixture must actually BE drifted, or 'nothing changed' proves nothing"
    assert after == before


# --- the storage walk's bucket coverage (#81 residual) ---------------------------------------------
# A bucket provisioned by an API call after the last config edit is in no static list. A walk of the
# configured list alone reports ZERO unregistered datasets for those buckets, and a zero in a drift
# report is read as "checked and clean".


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
    """A warehouse provisioned at runtime is in no static list — and must still be looked at."""
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records = [
        seeding.warehouse({"id": "acme-wh", "bucket": "acme-bucket", "project": "acme"}),
        seeding.warehouse({"id": "beta-wh", "bucket": "beta-bucket", "project": "beta"}),
        # A quarantined tenant's bucket is still listed: reporting what lies in it rewrites nothing.
        seeding.warehouse({"id": "gone-wh", "bucket": "gone-bucket", "project": "gone", "status": "deactivated"}),
    ]

    buckets = mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources)

    assert buckets[0] == "configured-bucket"  # the configured list still leads
    assert set(buckets) == {"configured-bucket", "acme-bucket", "beta-bucket", "gone-bucket"}
    assert report.incomplete == []


def test_an_unreadable_registry_is_reported_not_silently_narrowed(tmp_path: Path) -> None:
    """The posture that separates a report from a sweep.

    The sweep degrades to the configured list with a log line, costing one maintenance cycle. This
    may not: buckets nobody looked at must be named, or the resulting `unregistered_datasets: 0` is a
    zero that means "we did not look" — the one number this report must never print.
    """
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records_error = "control root unreachable"

    buckets = mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources)

    assert buckets == ["configured-bucket"]
    assert [i.source for i in report.incomplete] == ["registry:warehouses"]
    assert "UNSCANNED" in report.incomplete[0].reason
    assert "control root unreachable" in report.incomplete[0].reason


def test_a_registry_bucket_that_duplicates_the_configured_one_is_not_scanned_twice(tmp_path: Path) -> None:
    """The common case on a single-bucket estate — a doubled scan would double every finding."""
    report = mod.ReconcileReport(checked_at=datetime.now(UTC).isoformat())
    sources = mod.Sources()
    sources.warehouse_records = [seeding.warehouse({"id": "w", "bucket": "configured-bucket", "project": "p"})]

    assert mod._scannable_buckets(report, _settings_for_scan(tmp_path), sources) == ["configured-bucket"]


# --------------------------------------------------------------------------- #
# diff2 F3.3 — the scan opened ONE root while the estate has many
# --------------------------------------------------------------------------- #


def test_a_row_on_a_warehouse_root_that_names_another_warehouse_is_found(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every warehouse root is scanned, not the estate's alone: each tenant's names are in its OWN bucket, and a scan of
    one root would leave every other warehouse's layer UNREPORTED. And this report is the gate `purge_expired_trash`
    consults before deleting anything (`report_is_clean`), so a blind spot would certify an estate never looked at.

    The finding carries the root it was found on, because with more than one root in play "which bucket do I go and
    look in" is the only actionable part. A row is judged against ITS root: the estate's id is a served row on the
    estate's root and an unreachable one on a tenant's. The warehouse's own row on its root stays silent.
    """
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(estate.warehouse_root, "stray_tenant_ns")
    estate.top_level_row(estate.warehouse_root, ESTATE)

    report = estate.run()

    found = [(u.namespace, u.root) for u in report.unreachable_namespaces]
    assert found == [(ESTATE, estate.warehouse_root), ("stray_tenant_ns", estate.warehouse_root)]


def test_one_unreadable_warehouse_root_does_not_blind_the_whole_scan(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-root tolerance, and the alternative was measured and rejected.

    Raising on the first unreadable root turns ONE unreachable tenant bucket — a deleted warehouse,
    revoked credentials, a quarantined tenant — into a `CategoryUnavailable`, which blocks
    `report_is_clean` and with it the purge, for the WHOLE estate. So an unreadable root is named as an
    `IncompleteScan` (the input to distrust) while every readable root still reports, which is exactly
    the rule the storage walk follows.
    """
    estate = _Estate(tmp_path, stores)
    # A root whose index Lance cannot open, as a bucket the store answers with what is no Lance manifest.
    gone = f"bkt-gone-{token_hex(4)}"
    store = boto3.client("s3", endpoint_url=stores.store_url, aws_access_key_id="unit", aws_secret_access_key="unit", region_name="us-east-1")
    store.create_bucket(Bucket=gone)
    store.put_object(Bucket=gone, Key="__manifest/_versions/1.manifest", Body=b"not a Lance manifest")
    seeding.put_warehouse(estate.stores.database_url, {"id": "wh-gone", "bucket": gone, "project": "acme"})
    estate.top_level_row(estate.warehouse_root, "still_found")

    report = estate.run()

    # The category still REPORTS — it is not unavailable…
    assert "unreachable_namespaces" not in {u.category for u in report.unavailable}
    assert [u.namespace for u in report.unreachable_namespaces] == ["still_found"]
    # …and the unreadable root is named rather than silently dropped.
    assert any(i.source == f"catalog:namespaces:s3://{gone}" for i in report.incomplete), f"the unreadable root was not reported: {report.incomplete}"


def test_the_doorless_category_is_reported_but_does_not_gate_the_purge(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T8. A category counted into `total` makes `report_is_clean` refuse, and NO endpoint in the product removes or
    moves an unreachable namespace row.

    So the gate was not strict, it was unsatisfiable. MEASURED on the live estate 2026-08-16: the
    doorless categories sat at 5 and 3 with every other category at zero, meaning `report_is_clean`
    could never return None by any action an operator could take, and the #79 purge could not be
    reached at all.

    The gate's job is to prove the STORAGE state is understood before deleting expired trash bytes.
    An unreachable namespace row is a fact about naming, not about which bytes exist, and cannot change which bytes
    the purge touches.

    Both halves are asserted, and the second is the one that matters: the category must still be
    COUNTED and NAMED. Excluding them from the report rather than from the gate would trade an
    unreachable purge for invisible drift.
    """
    estate = _Estate(tmp_path, stores)
    estate.top_level_row(str(estate.data), "legacy_ns")
    # A namespace whose properties carry no uuid leaves `ghost_namespaces` unread, which judges grants alone.
    estate.catalog(str(estate.data)).create_namespace(CreateNamespaceRequest(id=["legacy_ns", "unnamed"]))
    report = estate.run()

    assert [u.category for u in report.unavailable] == ["ghost_namespaces"], report.unavailable
    assert report.counts["unreachable_namespaces"] == 1, "the category must still be COUNTED"
    assert [n.namespace for n in report.unreachable_namespaces] == ["legacy_ns"], "…and still NAMED"
    assert report.total == 0, f"a doorless category still gates the purge: counts={report.counts} total={report.total}"
    walked = report.model_copy(update={"skipped": []})
    assert report_is_clean(walked) is None, "a report whose only drift is doorless still blocks the purge"


def test_a_category_with_a_door_still_gates(stores: _Stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The exclusion is a named set (`NON_GATING_CATEGORIES`), not a general relaxation. A ghost project has a door —
    revoke its tuples — so it must still block the purge."""
    estate = _Estate(tmp_path, stores)
    estate.fga.tuples["project:ghosty"] = [("user:mallory", "admin")]
    report = estate.run()

    assert report.counts["ghost_projects"] == 1
    assert report.total == 1, "a clearable category must still gate"
    assert report_is_clean(report) is not None


# --------------------------------------------------------------------------- #
# what the catalog's doors write while a sweep reads
# --------------------------------------------------------------------------- #

#: How long a create a case holds open waits for the report to wait for it before committing regardless: on a report
#: that does not wait, the commit lands after the rows were read.
_HOLD_SECONDS = 10.0


class _MidSweep:
    """What a case's doors leave open while the report runs, ended when the test ends."""

    def __init__(self, estate: _Estate) -> None:
        self.estate = estate
        self.open: list[psycopg.Connection] = []
        self.committers: list[threading.Thread] = []
        #: Each create committed before the report was seen waiting, which stages no race at all.
        self.committed_unwaited: list[str] = []

    def project_being_created(self, project_id: str) -> psycopg.Connection:
        """The project's row in a create's open transaction, whose grant the census reads, as `create_with_grants` writes
        them: the row, then the grant, then the commit."""
        connection = seeding.project_being_created(self.estate.stores.database_url, {"id": project_id, "created_by": "bob"})
        self.open.append(connection)
        self.estate.fga.tuples[f"project:{project_id}"] = [("user:bob", "admin")]
        return connection

    def commit_once_the_report_waits(self, connection: psycopg.Connection) -> None:
        """Commit ``connection`` from a thread of its own once the report waits for it, or record that it never did.

        The report's wait begins by taking a transaction id of its own, the first one after the census, and ends that
        transaction at once: once the server has completed an id newer than this create's, the report is waiting on it.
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
        """A table's row, which its create commits before it grants the table and before the manifest names it."""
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
    """Every finding a case's write could be mistaken for, and the categories and sources the report could not judge."""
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
                    "unreferenced_projects",
                ],
            },
            id="a-create-that-outlives-the-wait",
        ),
    ],
)
def test_a_record_written_during_a_sweep_is_never_treated_as_missing(
    stage: Callable[[_MidSweep], Callable[[], fga_reads.GrantCensus]], expected: dict[str, list[str]], stores: _Stores, tmp_path: Path
) -> None:
    """Each case is a catalog door writing while the report reads, in the order the door writes. A project's or
    warehouse's grant is written inside its row's transaction, so a census can count a grant whose row has not committed;
    a table's row commits before its grant and its grant before its manifest names it; a warehouse's bucket is
    provisioned before its row's transaction begins. None of them may read as a ghost, an unreferenced project, an
    ungoverned table or an orphan bucket, and a create the report cannot wait out leaves the categories it would judge
    unavailable, naming why, rather than judged against rows it may be missing."""
    sweep = _MidSweep(_Estate(tmp_path, stores))
    try:
        census = stage(sweep)
        report = sweep.estate.run(census)
    finally:
        sweep.end()

    assert (_named(report), sweep.committed_unwaited) == (expected, [])
