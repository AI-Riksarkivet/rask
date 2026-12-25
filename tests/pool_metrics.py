"""The metrics the pools on the catalog's database export, read back through a reader of the test's own."""

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader, NumberDataPoint
from pydantic import BaseModel, Field

from lakehouse import database


class ExportedPool(BaseModel):
    """One pool's metrics; `waits` are counted by the `error.type` they ended with, "" for none."""

    connections: dict[str, int] = Field(default_factory=dict)
    limit: int | None = None
    timeouts: int = 0
    waits: dict[str, int] = Field(default_factory=dict)
    credential_issued: int | None = None
    credential_refresh: int | None = None


@pytest.fixture
def pool_metrics(monkeypatch: pytest.MonkeyPatch) -> InMemoryMetricReader:
    """The reader every pool the test opens after this fixture exports to."""
    reader = InMemoryMetricReader()
    monkeypatch.setattr(database, "_INSTRUMENTS", database._pool_instruments(MeterProvider(metric_readers=[reader]).get_meter("lance.database")))
    return reader


def exported_pools(reader: InMemoryMetricReader) -> dict[str, ExportedPool]:
    """Each pool's current metrics, by the pool's name."""
    pools: dict[str, ExportedPool] = {}
    data = reader.get_metrics_data()
    for metric in (metric for resource in (data.resource_metrics if data is not None else ()) for scope in resource.scope_metrics for metric in scope.metrics):
        for point in metric.data.data_points:
            attributes = point.attributes or {}
            if (name := attributes.get("db.client.connection.pool.name")) is None:
                continue  # a statement's, which is counted for all pools together
            pool = pools.setdefault(str(name), ExportedPool())
            match metric.name, point:
                case "db.client.connection.count", NumberDataPoint():
                    pool.connections[str(attributes["db.client.connection.state"])] = int(point.value)
                case "db.client.connection.max", NumberDataPoint():
                    pool.limit = int(point.value)
                case "db.client.connection.timeouts", NumberDataPoint():
                    pool.timeouts = int(point.value)
                case "db.client.connection.wait_time", HistogramDataPoint():
                    pool.waits[str(attributes.get("error.type", ""))] = point.count
                case "database.credential.issued", NumberDataPoint():
                    pool.credential_issued = int(point.value)
                case "database.credential.refresh", NumberDataPoint():
                    pool.credential_refresh = int(point.value)
    return pools


def exported_statements(reader: InMemoryMetricReader) -> list[tuple[dict[str, object], int]]:
    """The attributes of each kind of statement measured, and how many ran, ordered by attributes."""
    data = reader.get_metrics_data()
    found = [
        (dict(point.attributes or {}), point.count)
        for resource in (data.resource_metrics if data is not None else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "db.client.operation.duration"
        for point in metric.data.data_points
        if isinstance(point, HistogramDataPoint)
    ]
    return sorted(found, key=lambda kind: sorted((key, str(value)) for key, value in kind[0].items()))
