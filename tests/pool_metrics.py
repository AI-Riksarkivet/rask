"""What a process's pools on the catalog's database export, read through a reader of the test's own as the platform's
gateway reads them.

`pool_metrics` makes the pools' instruments as `lakehouse.database` makes them, on a meter provider of the test's own, so
every pool the test opens exports to its reader; `exported_pools` reads each pool's metrics from it by the pool's name.
"""

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader, NumberDataPoint
from pydantic import BaseModel, Field

from lakehouse import database


class ExportedPool(BaseModel):
    """One pool's metrics as a reader exports them; its waits counted by the ``error.type`` they ended with ("" for none)."""

    connections: dict[str, int] = Field(default_factory=dict)
    limit: int | None = None
    timeouts: int = 0
    waits: dict[str, int] = Field(default_factory=dict)
    credential_issued: int | None = None
    credential_refresh: int | None = None


@pytest.fixture
def pool_metrics(monkeypatch: pytest.MonkeyPatch) -> InMemoryMetricReader:
    """The reader every pool the test opens exports to, its metrics made as `lakehouse.database` makes them."""
    reader = InMemoryMetricReader()
    monkeypatch.setattr(database, "_INSTRUMENTS", database._pool_instruments(MeterProvider(metric_readers=[reader]).get_meter("lance.database")))
    return reader


def exported_pools(reader: InMemoryMetricReader) -> dict[str, ExportedPool]:
    """Each pool's metrics as ``reader`` collects them now, by the pool's name."""
    pools: dict[str, ExportedPool] = {}
    data = reader.get_metrics_data()
    for metric in (metric for resource in (data.resource_metrics if data is not None else ()) for scope in resource.scope_metrics for metric in scope.metrics):
        for point in metric.data.data_points:
            attributes = point.attributes or {}
            pool = pools.setdefault(str(attributes["db.client.connection.pool.name"]), ExportedPool())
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
