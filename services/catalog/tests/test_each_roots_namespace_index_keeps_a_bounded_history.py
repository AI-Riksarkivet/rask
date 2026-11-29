"""Each root's namespace index keeps a bounded history, and the catalog still reads its latest ([[LH-251]]).

A ``dir`` root keeps its namespaces and tables as rows of the ``__manifest`` Lance table
(``lance_docs/ns_catalog/catalog/dir/index.md`` § V2: Manifest), and every namespace operation rewrites it as a new
version that nothing in the backend reclaims (measured on pylance 13.0.0: one version per operation, a dropped id
readable at latest - 1). The catalog, its only writer, reclaims each root's history on its own timer with Lance's
``cleanup_old_versions``, and a connection it holds is never older than that history's retention allows, because the
backend reloads a held ``__manifest`` by probing only the version after it (lance v13.0.0
``rust/lance-namespace-impls/src/dir/manifest.rs``, ``DatasetConsistencyWrapper``).
"""

import importlib.util
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, cast

import boto3
import lance
import pytest
from fastapi.testclient import TestClient
from lance_namespace import CreateNamespaceRequest, DropNamespaceRequest, LanceNamespace, connect
from pydantic import BaseModel, ConfigDict

from lakehouse.records.warehouse_records import WarehouseRecord
from tests import seeding, served_warehouses
from tests.app_state import app_of
from tests.postgres_server import PostgresDatabase


if TYPE_CHECKING:
    from catalog.api.manifest_reclaim import ManifestReclaimTick


class Catalog(BaseModel):
    """The catalog app over a ``dir`` estate root, a registered warehouse on its bucket, and the database its row is in."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: TestClient
    estate: str
    warehouse: WarehouseRecord
    database_url: str


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, catalog_database: PostgresDatabase) -> Iterator[Catalog]:
    """The catalog with its own namespace connections, keeping no ``__manifest`` version but the latest, its tenant's
    warehouse on a bucket of a moto server."""
    estate = tmp_path / "estate"
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(estate),
        "LANCE_S3_ENDPOINT": moto_url,
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_MANIFEST_RETAIN_SECONDS": "0",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    served = served_warehouses.serve_warehouse(catalog_database.url, get_settings(), {"id": "tenant", "project": "p"})
    with TestClient(app) as client:
        yield Catalog(client=client, estate=str(estate), warehouse=served, database_url=catalog_database.url)
    get_settings.cache_clear()


def _tenant(catalog: Catalog) -> LanceNamespace:
    """The tenant warehouse's directory catalog, as a second writer to its root opens it."""
    from catalog.core.config import get_settings

    return served_warehouses.catalog_of(get_settings(), catalog.warehouse)


def _reclaim(catalog: Catalog) -> ManifestReclaimTick:
    """One reclaim tick on the catalog app's own event loop, as its timer runs one."""
    from catalog.api import manifest_reclaim
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings

    assert catalog.client.portal is not None, "the reclaim ticks inside the app's lifespan"
    return catalog.client.portal.call(manifest_reclaim.tick, Tick(app_of(catalog.client), get_settings()))


@pytest.fixture
def failed_roots(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[int]]:
    """The tick's ``catalog.manifest_reclaim.failed`` counter, built by its own module against an in-memory reader:
    each exported series' count. Requested before the catalog, so the app starts on the measured counter."""
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint

    from catalog.api import manifest_reclaim as tick

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    spec = importlib.util.find_spec(tick.__name__)
    assert spec is not None and spec.loader is not None, "the tick's module has no loader to run it again with"
    measured = importlib.util.module_from_spec(spec)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(otel_metrics, "get_meter", lambda name, *_args, **_kwargs: provider.get_meter(name))
        spec.loader.exec_module(measured)
    monkeypatch.setattr(tick, "_failed", measured._failed)

    def counts() -> list[int]:
        found: list[int] = []
        data = reader.get_metrics_data()
        for resource in data.resource_metrics if data is not None else ():
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name != "catalog.manifest_reclaim.failed":
                        continue
                    # A counter only ever yields `NumberDataPoint`, the member of the reader's point union that has a value.
                    found.extend(int(point.value) for point in cast(Sequence[NumberDataPoint], metric.data.data_points))
        return found

    return counts


def _index(root: str, version: int | None = None) -> lance.LanceDataset:
    """The ``__manifest`` index at ``root``, at ``version`` or its latest, opened on the catalog's own store options."""
    from catalog.core.config import get_settings

    return lance.dataset(f"{root}/__manifest", version=version, storage_options=get_settings().storage_options().in_clear())


def _object_ids(root: str, version: int) -> list[str]:
    return _index(root, version).to_table(columns=["object_id"]).column(0).to_pylist()


def _versions(root: str) -> list[int]:
    return [int(v["version"]) for v in _index(root).versions()]


def test_the_reclaim_keeps_each_roots_history_bounded_and_the_catalog_reads_the_latest(catalog: Catalog) -> None:
    """Every root keeps only its retained versions, no retained version holds a dropped id, and a connection the
    catalog built before another writer moved its root on still lists what that writer made."""
    assert catalog.client.post("/v1/namespace/lance_catalog$kept/create", json={}).status_code == 200
    replica = connect("dir", {"root": catalog.estate})
    replica.create_namespace(CreateNamespaceRequest(id=["lance_catalog", "other"]))
    replica.create_namespace(CreateNamespaceRequest(id=["lance_catalog", "gone"]))
    replica.drop_namespace(DropNamespaceRequest(id=["lance_catalog", "gone"]))
    tenant = _tenant(catalog)
    for name in ("w_kept", "w_gone"):
        tenant.create_namespace(CreateNamespaceRequest(id=["tenant", name]))
    tenant.drop_namespace(DropNamespaceRequest(id=["tenant", "w_gone"]))

    _reclaim(catalog)

    warehouse = catalog.warehouse.root_uri
    assert {root: len(_versions(root)) for root in (catalog.estate, warehouse)} == {catalog.estate: 1, warehouse: 1}
    assert [v for v in _versions(catalog.estate) if "lance_catalog$gone" in _object_ids(catalog.estate, v)] == []
    assert [v for v in _versions(warehouse) if "tenant$w_gone" in _object_ids(warehouse, v)] == []
    listed = catalog.client.get("/v1/namespace/lance_catalog/list")
    assert listed.status_code == 200, listed.text
    assert sorted(listed.json()["namespaces"]) == ["kept", "other"]


def test_a_root_the_reclaim_cannot_read_is_counted_and_leaves_the_others(failed_roots: Callable[[], list[int]], catalog: Catalog, moto_url: str) -> None:
    """A root whose index Lance cannot open fails alone: the tick still completes, reclaims every other root, and counts
    the failure on a series the catalog created at 0 when it started, so the first failure is an increase."""
    broken = f"broken-{token_hex(4)}"
    store = boto3.client("s3", endpoint_url=moto_url, aws_access_key_id="test", aws_secret_access_key="test", region_name="us-east-1")
    store.create_bucket(Bucket=broken)
    store.put_object(Bucket=broken, Key="__manifest/_versions/1.manifest", Body=b"not a Lance manifest")
    seeding.put_warehouse(catalog.database_url, {"id": "broken", "bucket": broken, "project": "p"})
    tenant = _tenant(catalog)
    for name in ("one", "two"):
        tenant.create_namespace(CreateNamespaceRequest(id=["tenant", name]))

    at_start = failed_roots()

    tick = _reclaim(catalog)

    expected = ([0], 1, [catalog.estate, catalog.warehouse.root_uri], [1])
    assert (at_start, tick.failed, [done.root for done in tick.reclaimed], failed_roots()) == expected


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(
    ("age", "built_again"),
    [pytest.param(99.999, False, id="younger-than-a-quarter"), pytest.param(100.0, True, id="a-quarter-of-the-retention")],
)
def test_a_connection_is_built_again_once_a_quarter_of_the_retention_old(
    age: float, built_again: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 400 s of retention a connection is served for 100 s, and three quarters of the retention stay between the
    last read a served connection made and any version the reclaim removes: the margin for clocks that disagree."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(tmp_path),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "LANCE_MANIFEST_RETAIN_SECONDS": "400",
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import Settings
    from catalog.core.namespace import NamespaceConnections

    settings, clock = Settings(), _Clock()
    connections = NamespaceConnections(clock=clock)
    first = connections.connection(settings)
    clock.now = age

    served = connections.connection(settings)

    assert (served is not first) is built_again


def test_the_namespace_index_is_written_without_indexes_of_its_own(catalog: Catalog) -> None:
    """The catalog's connections leave ``inline_optimization_enabled`` off: measured over moto at 100 and 1,000
    objects, the three spec indexes made a namespace create 16 store requests instead of 12 and a describe 6 instead
    of 3, since the unindexed index is one data file a read takes in one GET."""
    assert catalog.client.post("/v1/namespace/lance_catalog$one/create", json={}).status_code == 200

    indexes = lance.dataset(f"{catalog.estate}/__manifest").describe_indices()

    assert indexes == []
