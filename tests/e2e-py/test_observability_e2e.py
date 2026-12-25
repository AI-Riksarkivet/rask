"""One table created on a deployed estate shows up in GreptimeDB as a metric, a trace and logs.

`make e2e-observability` runs this. It needs `LANCE_E2E_CATALOG_URL` and `LANCE_E2E_GREPTIME_URL`, the addresses at which
the catalog and GreptimeDB are reached.
"""

import os
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pyarrow as pa
import pytest
import requests
from commit_feed import follow, head
from credentials import Credential, credential
from liveness import skip_unless_live
from principals import DEX_CLIENT, DEX_SCOPE
from topology import namespace_id

from lakehouse.arrow_ipc import ARROW_STREAM_MEDIA_TYPE, encode_arrow_stream


CATALOG = os.environ.get("LANCE_E2E_CATALOG_URL", "")
GREPTIME = os.environ.get("LANCE_E2E_GREPTIME_URL", "")
DEX = os.environ.get("LANCE_E2E_DEX", "http://localhost:5556/dex")
DEX_SECRET = credential(Credential.DEX_SECRET, "lance-catalog-secret")
ARROW = {"content-type": ARROW_STREAM_MEDIA_TYPE}
#: The topic on which the catalog announces each commit. The maintenance worker reads it.
LINEAGE_TOPIC = "lineage.events.v1"
#: The maintenance worker's service name (`maintenance.appId`).
MAINTENANCE = "maintenance"

pytestmark = [pytest.mark.e2e, pytest.mark.observability]


def _auth_headers() -> dict[str, str]:
    """A Dex user's bearer header when the catalog asks for one, `{}` when it answers without."""
    try:
        probe = requests.get(f"{CATALOG}/v1/namespace/$/list", timeout=5)
    except Exception:
        return {}
    if probe.status_code != 401:
        return {}
    data = {
        "grant_type": "password",
        "client_id": DEX_CLIENT,
        "username": "alice@example.com",
        "password": "password",
        "scope": DEX_SCOPE,
    }
    if DEX_SECRET:
        data["client_secret"] = DEX_SECRET
    try:
        body = requests.post(f"{DEX}/token", data=data, timeout=10).json()
    except Exception:
        pytest.skip(f"stack is governed (catalog 401s) but Dex is not reachable at {DEX}")
    if "id_token" not in body:
        pytest.skip(f"stack is governed but the Dex password grant failed: {body}")
    return {"Authorization": f"Bearer {body['id_token']}"}


class _FeedReader:
    """A `commit_feed.Reader` whose session carries the run's bearer, if it has one."""

    def __init__(self, auth: dict[str, str]) -> None:
        self.http = requests.Session()
        self.http.headers.update(auth)


def _eventually(fn: Callable[[], Any], *, timeout: float = 60.0, interval: float = 3.0) -> Any:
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


#: Every query is bounded by time. Unbounded, a count over a large table runs GreptimeDB out of memory (HTTP 500), and it
#: would pass on old rows after the collector had stopped.
_RECENT = "timestamp > now() - INTERVAL '15 minutes'"

#: The opposite question cannot be asked: GreptimeDB answers 500 to a predicate that must match NULL in `trace_id`, which
#: is indexed.
_HAS_TRACE = "trace_id IS NOT NULL AND trace_id != ''"


def _gt_sql(query: str) -> list[list[Any]]:
    """Run SQL against GreptimeDB and return the result rows."""
    r = requests.get(f"{GREPTIME}/v1/sql", params={"db": "public", "sql": query}, timeout=10)
    r.raise_for_status()
    return r.json()["output"][0]["records"]["rows"]


def _gt_promql_sum(query: str) -> float:
    """The sum of the series an instant PromQL query answers."""
    r = requests.get(f"{GREPTIME}/v1/prometheus/api/v1/query", params={"query": query}, timeout=10)
    r.raise_for_status()
    return sum(float(s["value"][1]) for s in r.json()["data"]["result"])


def _create_table(table_id: str, namespace: str, auth: dict[str, str], trace_id: str) -> None:
    """Create a namespace and a table in it. The table's create is made in the trace `trace_id`."""
    created = requests.post(f"{CATALOG}/v1/namespace/{namespace}/create", json={}, headers=auth, timeout=30)
    assert created.status_code == 200, created.text
    rows = pa.table({"id": pa.array([1, 2, 3], pa.int64())})
    resp = requests.post(
        f"{CATALOG}/v1/table/{table_id}/create?mode=overwrite",
        data=encode_arrow_stream(rows),
        headers=ARROW | auth | {"traceparent": f"00-{trace_id}-{uuid.uuid4().hex[:16]}-01"},
        timeout=60,
    )
    assert resp.status_code == 200, resp.text


@pytest.fixture(scope="module")
def pipeline_run() -> Iterator[dict[str, Any]]:
    """One table created in a trace of its own and served on the commit feed, with the feed's metric read before it."""
    if not (CATALOG and GREPTIME):
        pytest.skip("set LANCE_E2E_CATALOG_URL / _GREPTIME_URL (see module docstring)")
    probes = (
        ("catalog", CATALOG, "/livez"),
        ("greptime", GREPTIME, "/health"),
    )
    for name, url, probe in probes:
        skip_unless_live(f"{url.rstrip('/')}{probe}", what=name)

    auth = _auth_headers()
    token = uuid.uuid4().hex[:8]
    namespace = namespace_id(f"obsns{token}")
    table_id = f"{namespace}$obsns{token}tbl"
    metric_query = 'sum(catalog_commit_feed_events_total{lance_catalog_outcome="served"})'
    before = _gt_promql_sum(metric_query)
    reader = _FeedReader(auth)

    cursor = head(reader)
    trace_id = uuid.uuid4().hex
    try:
        _create_table(table_id, namespace, auth, trace_id)
        follow(reader, since=cursor, table=table_id, until=bool)
        yield {"table_id": table_id, "metric_query": metric_query, "served_before": before, "auth": auth, "trace_id": trace_id}
    finally:
        # When the namespace's own create failed there is nothing to drop, which answers 404.
        dropped = requests.post(f"{CATALOG}/v1/namespace/{namespace}/drop", params={"purge": "true"}, json={"behavior": "Cascade"}, headers=auth, timeout=60)
        assert dropped.status_code in (200, 404), dropped.text[-400:]


def test_custom_metric_incremented(pipeline_run: dict[str, Any]) -> None:
    """The catalog counts the events its commit feed serves, and the fixture's read of the feed was one more."""
    before = pipeline_run["served_before"]
    query = pipeline_run["metric_query"]

    def metric_increased() -> float | None:
        after = _gt_promql_sum(query)
        return after if after > before else None

    assert _eventually(metric_increased) > before


def test_distributed_trace_spans_catalog_to_the_maintenance_worker(pipeline_run: dict[str, Any]) -> None:
    """The trace of the create holds the rows pod's publish on the bus and the maintenance worker's handling of it.

    The wait is for those two spans by name. The worker's span is exported when it ends, after the calls it made, so the
    worker already appears in the trace before it.
    """
    query = f"SELECT DISTINCT service_name, span_name FROM opentelemetry_traces WHERE trace_id = '{pipeline_run['trace_id']}' AND {_RECENT}"
    joined = {("catalog-rows", f"publish {LINEAGE_TOPIC}"), (MAINTENANCE, f"process {LINEAGE_TOPIC}")}

    def joined_trace() -> set[tuple[str, str]]:
        named = {(service, name) for service, name in _gt_sql(query)}
        assert joined <= named, f"the trace lacks {sorted(joined - named)}; it holds {sorted(named)}"
        return named

    _eventually(joined_trace)


def test_logs_populated(pipeline_run: dict[str, Any]) -> None:
    """`opentelemetry_logs` holds the logs the services export and those the collector reads from the other pods.

    A service's own line is found under the trace of the request that wrote it.
    """

    def app_and_infra_logs_present() -> bool | None:
        # A line a service logs inside a request carries a trace id, and a line read from a pod's log file carries none.
        # The second kind is counted by subtraction, since GreptimeDB fails the direct question (`_HAS_TRACE`).
        app = int(_gt_sql(f"SELECT count(*) FROM opentelemetry_logs WHERE {_RECENT} AND {_HAS_TRACE}")[0][0])
        total = int(_gt_sql(f"SELECT count(*) FROM opentelemetry_logs WHERE {_RECENT}")[0][0])
        infra = total - app
        return (app > 0 and infra > 0) or None

    assert _eventually(app_and_infra_logs_present)

    # The catalog logs a refused query inside its request, so that line carries this request's trace.
    trace_id = uuid.uuid4().hex
    refused = requests.post(
        f"{CATALOG}/v1/table/{pipeline_run['table_id']}/query",
        json={"k": 1, "filter": "nope = 1", "vector": {}},
        headers=pipeline_run["auth"] | {"traceparent": f"00-{trace_id}-{uuid.uuid4().hex[:16]}-01"},
        timeout=30,
    )
    assert refused.status_code == 404, refused.text
    _eventually(lambda: int(_gt_sql(f"SELECT count(*) FROM opentelemetry_logs WHERE {_RECENT} AND trace_id = '{trace_id}'")[0][0]) > 0)
