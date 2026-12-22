"""The W3C trace that joins a request with its log lines, audit records, commits and events (ADR 0209).

A caller may send any well-formed `traceparent`, so grant and attribute nothing on a trace id.
"""

import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final, TypeIs, override

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator


if TYPE_CHECKING:
    from fastapi.telemetry import TelemetryConfig


#: A `traceparent` of W3C Trace Context level 1, version `00`; an id of all zeros is invalid.
_TRACEPARENT: Final = re.compile(r"00-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}")
#: One `tracestate` list-member of W3C Trace Context level 1: a key, a tenant's `id@system` included, and a value.
_TRACESTATE_KEY: Final = r"(?:[a-z][_0-9a-z\-*/]{0,255}|[a-z0-9][_0-9a-z\-*/]{0,240}@[a-z][_0-9a-z\-*/]{0,13})"
_TRACESTATE_VALUE: Final = r"[\x20-\x2b\x2d-\x3c\x3e-\x7e]{0,255}[\x21-\x2b\x2d-\x3c\x3e-\x7e]"
_TRACESTATE_MEMBER: Final = re.compile(rf"[ \t]*{_TRACESTATE_KEY}={_TRACESTATE_VALUE}[ \t]*")
_TRACESTATE_MEMBERS: Final = 32
#: Records are written and read as W3C Trace Context whatever propagators the process is configured with.
_PROPAGATOR: Final = TraceContextTextMapPropagator()
#: What a log line and an audit record show with no trace.
NO_TRACE: Final = "-"


def is_traceparent(value: object) -> TypeIs[str]:
    """Whether `value` is a well-formed W3C `traceparent` (version `00`)."""
    return isinstance(value, str) and _TRACEPARENT.fullmatch(value) is not None


def is_tracestate(value: object) -> TypeIs[str]:
    """Whether `value` is a well-formed W3C `tracestate`: at most 32 list-members."""
    if not isinstance(value, str):
        return False
    members = value.split(",")
    return len(members) <= _TRACESTATE_MEMBERS and all(_TRACESTATE_MEMBER.fullmatch(member) for member in members)


def extracted(fields: dict[str, str]) -> Context:
    """The trace context `fields` carry (`traceparent`, `tracestate`); empty for none or a malformed one."""
    return _PROPAGATOR.extract(fields)


def current_trace_id() -> str | None:
    """The 32-hex id of the trace the caller runs under, or `None` outside one."""
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def current_trace_context() -> dict[str, str]:
    """The active span's `traceparent` and, where set, `tracestate`; empty outside a span."""
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    return carrier


def current_traceparent() -> str | None:
    """The active span's `traceparent`, or `None` outside one."""
    return current_trace_context().get("traceparent")


@contextmanager
def continuing(traceparent: str | None, tracestate: str | None = None) -> Generator[None]:
    """Run the block under the trace `traceparent` names, for work done later on behalf of the request that recorded it.

    An absent or malformed `traceparent` leaves the caller's own trace in place, and a malformed `tracestate` is left out.
    """
    if not is_traceparent(traceparent):
        yield
        return
    carrier = {"traceparent": traceparent} | ({"tracestate": tracestate} if is_tracestate(tracestate) else {})
    token = otel_context.attach(extracted(carrier))
    try:
        yield
    finally:
        otel_context.detach(token)


class CorrelationFilter(logging.Filter):
    """Put the current trace id, or `-`, on every record as `trace_id`, which the log format names.

    It drops no record. Put it on a handler: a logger's filter does not see records its child loggers pass up.
    """

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = current_trace_id() or NO_TRACE
        return True


#: Turns FastAPI's own telemetry off, for every app this library builds. Where the app factory's instrumentation is missing,
#: FastAPI (0.165.0) would trace the requests itself and hide that it is.
FRAMEWORK_TELEMETRY_OFF: Final[TelemetryConfig] = {"tracing": False, "metrics": False, "logs": False}

__all__ = [
    "FRAMEWORK_TELEMETRY_OFF",
    "NO_TRACE",
    "CorrelationFilter",
    "continuing",
    "current_trace_context",
    "current_trace_id",
    "current_traceparent",
    "extracted",
    "is_traceparent",
    "is_tracestate",
]
