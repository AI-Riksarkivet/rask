"""What an emitter counts of the events it did not get onto the bus (`lakehouse.events.undelivered`), read on a meter
provider of the test's own: every lane counts on ``<service>.<lane>_emit.failed`` by reason, and a lane that also publishes
by whether a row holds the event."""

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.util.types import Attributes

from lakehouse.events import undelivered


def counting(monkeypatch: pytest.MonkeyPatch, provider: MeterProvider) -> None:
    """Build every undelivered counter made from now on on ``provider``: an emitter builds its own when it is built."""
    monkeypatch.setattr(undelivered.metrics, "get_meter", lambda name, *_args, **_kwargs: provider.get_meter(name))


def _points(reader: InMemoryMetricReader, *, service: str, lane: str) -> list[tuple[Attributes, int]]:
    data = reader.get_metrics_data()
    return [
        (point.attributes, int(point.value))
        for resource in (data.resource_metrics if data is not None else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == f"{service}.{lane}_emit.failed"
        for point in metric.data.data_points
        if isinstance(point, NumberDataPoint)
    ]


def undelivered_counts(reader: InMemoryMetricReader, *, service: str, lane: str) -> dict[tuple[str, str], int]:
    """``<service>.<lane>_emit.failed`` of a lane that publishes as well as writing rows, as ``reader`` exports it, by
    reason and by whether a row holds the event."""
    return {
        (str((attributes or {})[f"lance.{service}.reason"]), str((attributes or {})[f"lance.{service}.staged"])): value
        for attributes, value in _points(reader, service=service, lane=lane)
    }


def lost_counts(reader: InMemoryMetricReader, *, service: str, lane: str) -> dict[str, int]:
    """``<service>.<lane>_emit.failed`` of a lane that only writes rows, as ``reader`` exports it: by reason, and by
    nothing else, since every event it counts is one no row holds."""
    counts: dict[str, int] = {}
    for attributes, value in _points(reader, service=service, lane=lane):
        assert set(attributes or {}) == {f"lance.{service}.reason"}, f"a lane that only writes rows counts by reason alone: {attributes}"
        counts[str((attributes or {})[f"lance.{service}.reason"])] = value
    return counts
