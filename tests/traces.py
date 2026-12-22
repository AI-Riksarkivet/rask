"""A W3C trace per name, for a test that sends several requests and tells their records apart: a request's log lines,
audit records, commits and events all carry its trace id."""

import hashlib


def trace_named(name: str) -> str:
    """The 32-hex trace id for `name`, the same on every call."""
    return hashlib.sha256(name.encode()).hexdigest()[:32]


def trace_id_of(traceparent: str) -> str:
    """The 32-hex trace id in a W3C `traceparent`."""
    return traceparent.split("-")[1]


def traceparent_named(name: str) -> dict[str, str]:
    """The `traceparent` header that sends a request in the trace named `name`."""
    return {"traceparent": f"00-{trace_named(name)}-00f067aa0ba902b7-01"}
