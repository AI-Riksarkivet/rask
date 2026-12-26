"""The estate's telemetry as GreptimeDB answers it."""

import os
import time
from collections.abc import Callable
from typing import Any, Final

import pytest
import requests


GREPTIME: Final = os.environ.get("LANCE_E2E_GREPTIME_URL", "").rstrip("/")

#: Every query is bounded by time. Unbounded, a count over a large table runs GreptimeDB out of memory (HTTP 500), and it
#: would pass on old rows after the collector had stopped.
RECENT: Final = "timestamp > now() - INTERVAL '15 minutes'"


def eventually(fn: Callable[[], Any], *, timeout: float = 60.0, interval: float = 3.0) -> Any:
    """Ask `fn` until it answers something truthy, else fail with its last answer or error.

    Metrics, traces and logs are exported in batches, so each arrives some seconds after what it describes.
    """
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if last:
                return last
        except Exception as exc:
            last = exc
        time.sleep(interval)
    pytest.fail(f"condition not met within {timeout}s (last={last!r})")


def sql(query: str) -> list[list[Any]]:
    """Run SQL against GreptimeDB and return the result rows."""
    r = requests.get(f"{GREPTIME}/v1/sql", params={"db": "public", "sql": query}, timeout=10)
    r.raise_for_status()
    return r.json()["output"][0]["records"]["rows"]


def spans_of(trace_id: str) -> set[tuple[str, str]]:
    """`(service, span)` of each recent span stored under `trace_id`."""
    return {(service, span) for service, span in sql(f"SELECT service_name, span_name FROM opentelemetry_traces WHERE {RECENT} AND trace_id = '{trace_id}'")}
