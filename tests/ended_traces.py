"""The spans a process ends while a test's block runs."""

from collections.abc import Generator
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


class EndedTraces:
    """The spans that ended so far, by trace."""

    def __init__(self, exporter: InMemorySpanExporter) -> None:
        self._exporter = exporter

    def roots(self) -> list[ReadableSpan]:
        """Every span with no parent, in the order they ended."""
        return [span for span in self._exporter.get_finished_spans() if span.parent is None]

    def under(self, root: ReadableSpan) -> list[ReadableSpan]:
        """The other spans of `root`'s trace, in the order they ended."""
        return [span for span in self._exporter.get_finished_spans() if span.parent is not None and span.context.trace_id == root.context.trace_id]


def failure_of(span: ReadableSpan) -> str | None:
    """The error's class a failed span names, or `None` for a span that did not fail.

    Where its status, its `error.type` and its events do not agree on that one class, all three are returned as text.
    """
    named = (span.attributes or {}).get("error.type")
    if (span.status.is_ok, span.status.description, span.events) == (named is None, named, ()):
        return None if named is None else str(named)
    return f"status {span.status.description!r}, error.type {named!r}, {len(span.events)} events"


@contextmanager
def ended_spans() -> Generator[InMemorySpanExporter]:
    """Keep every span the process ends in the block.

    The tracer provider is the process's, so the exporter is shut at the end and keeps nothing of a later test.
    """
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(TracerProvider())
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        yield exporter
    finally:
        exporter.shutdown()


@contextmanager
def ended_traces() -> Generator[EndedTraces]:
    """Read every trace the process ends in the block, its httpx calls among them."""
    HTTPXClientInstrumentor().instrument()
    try:
        with ended_spans() as exporter:
            yield EndedTraces(exporter)
    finally:
        HTTPXClientInstrumentor().uninstrument()
