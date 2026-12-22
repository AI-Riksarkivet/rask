"""Lance's own metrics, exported with the service's."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lakehouse import lance_metrics
from lakehouse.lance_metrics import register_lance_metrics


#: Runs in a process of its own, because OpenTelemetry takes the global meter provider once per process.
_A_PROCESS_THAT_READS_A_TABLE = """
import json, sys
import lance, pyarrow as pa
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
from lakehouse.lance_metrics import register_lance_metrics
registered = register_lance_metrics()
lance.write_dataset(pa.table({"a": [1, 2, 3]}), sys.argv[1])
lance.dataset(sys.argv[1]).to_table()
data = reader.get_metrics_data()
names = sorted({m.name for rm in (data.resource_metrics if data else []) for sm in rm.scope_metrics for m in sm.metrics})
print(json.dumps({"registered": registered, "names": names}))
"""


def test_a_registered_bridge_exports_lance_s_object_store_metrics(tmp_path: Path) -> None:
    """The real `lance.otel` runs, so an image built without pylance's `otel` extra fails here."""
    run = subprocess.run([sys.executable, "-c", _A_PROCESS_THAT_READS_A_TABLE, str(tmp_path / "t")], capture_output=True, text=True, check=True, timeout=120)

    answer = json.loads(run.stdout.splitlines()[-1])
    assert answer["registered"] is True
    assert {"lance_object_store_requests_total", "lance_cache_lookups_total"} <= set(answer["names"])


def test_bridge_failure_never_raises_into_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise RuntimeError("recorder exploded")

    monkeypatch.setattr(lance_metrics, "instrument_lance_metrics", boom)
    assert register_lance_metrics() is False
