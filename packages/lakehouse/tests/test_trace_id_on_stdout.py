"""What a service's log line on stdout carries, which is what an operator reads with `kubectl logs`."""

import io
import logging
from collections.abc import Iterator

import pytest

from lakehouse.process.log_handler import setup_logging


@pytest.fixture
def stdout_lines() -> Iterator[io.StringIO]:
    """What the real `rask-stdout` handler writes. A record can carry a field that its line does not print."""
    root = logging.getLogger()
    previous = list(root.handlers)
    for handler in previous:
        root.removeHandler(handler)
    setup_logging()
    handler = next(h for h in root.handlers if h.get_name() == "rask-stdout")
    assert isinstance(handler, logging.StreamHandler)
    buffer = io.StringIO()
    original_stream = handler.stream
    handler.setStream(buffer)
    try:
        yield buffer
    finally:
        handler.setStream(original_stream)
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in previous:
            root.addHandler(h)


@pytest.fixture
def instrumented() -> Iterator[None]:
    """`LoggingInstrumentor` active, as `opentelemetry-instrument` leaves it in a live service."""
    from opentelemetry.instrumentation.logging import LoggingInstrumentor

    instrumentor = LoggingInstrumentor()
    already = instrumentor.is_instrumented_by_opentelemetry
    if already:
        instrumentor.uninstrument()
    instrumentor.instrument(inject_trace_context=True)
    try:
        yield
    finally:
        instrumentor.uninstrument()


def test_a_record_written_inside_a_span_prints_its_trace_id(stdout_lines: io.StringIO, instrumented: None) -> None:
    from opentelemetry.sdk.trace import TracerProvider

    tracer = TracerProvider().get_tracer(__name__)
    with tracer.start_as_current_span("unit") as span:
        expected = format(span.get_span_context().trace_id, "032x")
        logging.getLogger("catalog.api.events_relay").error("events_relay_publish_failed")

    line = stdout_lines.getvalue()
    assert expected in line, f"the stdout line carries no trace id, so an operator holding one from a dashboard cannot grep for it: {line!r}"


def test_a_record_written_outside_a_span_still_formats(stdout_lines: io.StringIO, instrumented: None) -> None:
    """Outside a span OpenTelemetry sets the id to `0`, and the line must not show that as an id."""
    logging.getLogger("catalog.api.v1.endpoints.tables").warning("no span here")

    line = stdout_lines.getvalue()
    assert "no span here" in line, f"the record never reached stdout: {line!r}"
    assert "0" * 32 not in line, f"an all-zero trace id was printed as though it were real: {line!r}"


def test_the_formatter_survives_otel_never_having_run(stdout_lines: io.StringIO) -> None:
    """Without OpenTelemetry a record has no `otelTraceID`. A format that names a missing field prints a traceback in place of
    the line."""
    logging.getLogger("catalog.api.events_relay").info("otel is off")

    line = stdout_lines.getvalue()
    assert "otel is off" in line, f"the record was lost when otel was disabled: {line!r}"
    assert "Traceback" not in line and "--- Logging error ---" not in line, f"the formatter raised on a record with no otel attributes: {line!r}"


def test_a_record_prints_the_diagnostics_it_carries_in_extra(stdout_lines: io.StringIO) -> None:
    """The services log an event's cause in `extra`. An operator who reads a crash loop has nothing but this line."""
    logging.getLogger("maintenance.core.lineage_emit").warning(
        "maintenance_publish_failed",
        extra={"reason": "graph write refused", "checked": 350},
    )

    line = stdout_lines.getvalue()
    assert "graph write refused" in line, f"the cause was recorded on the record and dropped by the formatter: {line!r}"
    assert "350" in line, f"a non-string diagnostic never reached the line: {line!r}"


def test_a_record_carrying_nothing_extra_gains_no_trailing_noise(stdout_lines: io.StringIO, instrumented: None) -> None:
    """OpenTelemetry puts four fields of its own on every record, and they look just like a caller's `extra`."""
    logging.getLogger(f"{__name__}.bare").info("plain line")

    line = stdout_lines.getvalue().rstrip("\n")
    assert line.endswith("plain line"), f"a bare record grew a diagnostics tail: {line!r}"


def test_a_librarys_ambient_record_field_is_not_a_diagnostic(stdout_lines: io.StringIO) -> None:
    """uvicorn's records carry `color_message`, a second copy of the message with colour codes for its own formatter.

    The test logs to a logger of its own. uvicorn's configuration detaches the `uvicorn` loggers from the root handler, so
    another test that applies it would leave nothing here to read.
    """
    logging.getLogger(f"{__name__}.ambient").info(
        "Started server process [%d]",
        4242,
        extra={"color_message": "Started server process [\x1b[36m%d\x1b[0m]"},
    )

    line = stdout_lines.getvalue()
    assert "Started server process [4242]" in line, f"the record never reached stdout: {line!r}"
    assert "\x1b[36m" not in line, f"uvicorn's colour duplicate was rendered as a diagnostic: {line!r}"
