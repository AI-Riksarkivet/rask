"""A call to the namespace backend is a span of its own.

The backend reaches the object store from Rust, where no Python instrumentation sees it.
"""

from typing import TYPE_CHECKING, cast

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from catalog.core import native


if TYPE_CHECKING:
    from lance_namespace import LanceNamespace


class _Backend:
    def describe_table(self, _request: object) -> str:
        return "ok"


def test_a_backend_call_is_exported_as_a_span_named_for_its_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(native, "tracer", trace.get_tracer(__name__, tracer_provider=provider))

    answered = native.call(cast("LanceNamespace", _Backend()), "describe_table", object())

    assert (answered, [span.name for span in exporter.get_finished_spans()]) == ("ok", ["catalog.describe_table"])
