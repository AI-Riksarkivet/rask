"""The lance-plane entrypoints are assembled once (docs/adr/0047-the-python-estate-audit-2026-08-07-2026-09-05.md "The Python estate audit" DUP-12).

DUP-12: "The lance-service entrypoint is hand-assembled eight times; there is no
`make_lance_service_app`." Each opened `app = FastAPI(...)` at module level and then repeated the same five
steps in prose comments copied between them.

This pins what `lakehouse.service_app.factory` gives the catalog and maintenance: the copies had drifted, one service
serving no correlation layer at all, and nothing compared them.
"""

import asyncio
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lance_namespace import ErrorCode, InternalError, ServiceUnavailableError, UnauthenticatedError
from starlette.types import Message, Scope

from lakehouse.process.correlation import current_trace_id


LANCE_APPS = (
    ("catalog", "catalog.main"),
    ("maintenance", "maintenance.worker"),
)


@pytest.fixture(autouse=True)
def _catalog_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """`catalog.main` builds its settings at import, and the access key id has no default."""
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "x")


@contextmanager
def _probe_route(app: FastAPI) -> Generator[None]:
    """Add a probe route to a REAL, module-level app and take it away again.

    These apps are process-wide singletons — `catalog.main.app` is imported by every test that touches
    the catalog — so a route added here and left behind changes the live app's schema for every test
    that reads it after this one, which then fails for a reason that has nothing to do with it. Testing the real app is the point (a throwaway app built
    the same way proves only that the builder works), so the route goes on and comes off.
    """
    before = list(app.router.routes)
    schema = app.openapi_schema
    try:
        yield
    finally:
        app.router.routes[:] = before
        app.openapi_schema = schema


def _app(module_path: str) -> FastAPI:
    module = __import__(module_path, fromlist=["app"])
    app = module.app
    assert isinstance(app, FastAPI)
    return app


#: A caller's own trace, as W3C Trace Context's example writes one.
_CALLERS_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.mark.parametrize(
    ("name", "module_path", "sent"),
    [
        *[pytest.param(name, module, None, id=f"{name}-no-trace-sent") for name, module in LANCE_APPS],
        # The catalog's continuing of a caller's trace is pinned through its doors
        # (`test_every_event_and_commit_a_write_causes_carries_the_trace_of_the_request_that_caused_it`).
        *[
            pytest.param(name, module, f"00-{_CALLERS_TRACE}-00f067aa0ba902b7-01", id=f"{name}-the-callers-trace")
            for name, module in LANCE_APPS
            if name != "catalog"
        ],
    ],
)
def test_every_lance_app_runs_each_request_in_a_trace(name: str, module_path: str, sent: str | None) -> None:
    """Every lance app runs each request in a trace, the caller's where it sent one (ADR 0209): its id is the one
    correlation id, so a request with no ``traceparent`` of its own still has one whether or not an exporter is set.

    Driven through a REQUEST rather than by looking for the instrumentation on the app: what a handler reads as the
    current trace is the contract.
    """
    app = _app(module_path)
    with _probe_route(app):

        @app.get("/_probe_trace")
        async def _trace() -> dict[str, str | None]:
            return {"trace": current_trace_id()}

        trace_id = TestClient(app, raise_server_exceptions=False).get("/_probe_trace", headers={"traceparent": sent} if sent else {}).json()["trace"]
    assert (trace_id == _CALLERS_TRACE) if sent else (trace_id is not None and len(trace_id) == 32), trace_id


_CATALOG, _MAINTENANCE = (row[1] for row in LANCE_APPS)
#: One byte over the catalog's cap on a JSON body (`LANCE_MAX_JSON_BODY_BYTES`, 8 MiB), far under its bulk ceiling.
_OVER_THE_JSON_CAP = 8 * 1024 * 1024 + 1


@pytest.mark.parametrize(
    ("module_path", "path", "declared", "refused"),
    [
        pytest.param(_CATALOG, "/v1/table/t/insert", 2**40, True, id="catalog: a bulk write over its ceiling"),
        pytest.param(_CATALOG, "/v1/namespace/ns/create", _OVER_THE_JSON_CAP, True, id="catalog: a JSON door over the JSON cap"),
        pytest.param(_CATALOG, "/v1/table/t/insert", _OVER_THE_JSON_CAP, False, id="catalog: a bulk write of that size"),
        pytest.param(_MAINTENANCE, "/v1/table/t/insert", 2**40, True, id="maintenance"),
    ],
)
def test_every_lance_app_refuses_a_body_over_its_routes_cap_before_reading_it(module_path: str, path: str, declared: int, refused: bool) -> None:
    """The app factory takes the body cap as a required keyword and installs it (CTL-006), so a body declared over its
    route's cap is refused 413 from its Content-Length, before a byte of it is read. Only the catalog's bulk Arrow writes
    take the larger ceiling ([[LH-606]]): a JSON body is read and parsed on the serving loop at whatever size it is
    admitted."""
    answered: list[Message] = []
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        answered.append(message)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"content-length", str(declared).encode())],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }

    asyncio.run(_app(module_path)(scope, receive, send))

    start = next(message for message in answered if message["type"] == "http.response.start")
    assert ((start["status"], reads) == (413, 0)) is refused, answered


#: An object store that did not answer, as Lance reports one through pyarrow (`lakehouse.problems.outage`).
_STORE_DID_NOT_ANSWER = "LanceError(IO): Generic S3 error: error sending request for url (http://store:9000/b/t.lance/_versions/1.manifest)"


def _a_guards_refusal() -> Exception:
    """A guard's refusal for a store that did not answer, raised from the store's error (`lakehouse.problems.outage.store_refusal`)."""
    refusal = ServiceUnavailableError("the object store did not answer reading the record, so nothing was changed")
    refusal.__cause__ = OSError(_STORE_DID_NOT_ANSWER)
    return refusal


#: A write a store at its bucket quota refused, as pylance reports RustFS's answer (measured 2026-12-07 on RustFS 1.0.3).
_STORE_IS_FULL = (
    "LanceError(IO): single PUT of t/data/0011.lance failed after 3.787728ms (4000491 bytes, LANCE_INITIAL_UPLOAD_SIZE=5242880 bytes, "
    "LANCE_UPLOAD_CONCURRENCY=10): Generic S3 error: Error performing PUT http://store:9000/b/t/data/0011.lance in 1.721584ms - Server returned "
    'non-2xx status code: 400 Bad Request: <?xml version="1.0" encoding="UTF-8"?><Error><Code>InvalidRequest</Code><Message>Bucket quota '
    "exceeded. Current usage: 1000787 bytes, limit: 1048576 bytes</Message></Error>"
)


def _a_doors_fault_at_a_full_store() -> Exception:
    """A door's own report of a write that failed, raised from the store's refusal at its quota."""
    fault = InternalError("the write failed")
    fault.__cause__ = OSError(_STORE_IS_FULL)
    return fault


@pytest.mark.parametrize(("name", "module_path"), LANCE_APPS, ids=[row[0] for row in LANCE_APPS])
@pytest.mark.parametrize(
    ("failure", "status", "code", "logged"),
    [
        pytest.param(lambda: UnauthenticatedError("expired token"), 401, int(ErrorCode.UNAUTHENTICATED), [], id="a-lance-error"),
        # A store outage is answered where it is caught and never raised on: an answer re-raised to the server is logged
        # by it a second time, as an unhandled exception at ERROR.
        pytest.param(lambda: OSError(_STORE_DID_NOT_ANSWER), 503, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_unavailable"], id="a-store-outage"),
        # A door that names the outage itself, as a guard does, raising its refusal from the store's own error: the same
        # retryable 503, recorded once as the outage it is, never as a crash with its traceback.
        pytest.param(_a_guards_refusal, 503, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_unavailable"], id="a-door-naming-the-outage"),
        # A store at its bucket quota answered, and the service is not at fault: 507 with the spec's code 17, recorded once
        # and never as a crash, whether the store's refusal arrives bare or as the cause of a door's own 500 (ADR 0234).
        pytest.param(lambda: OSError(_STORE_IS_FULL), 507, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_full"], id="a-store-at-its-quota"),
        pytest.param(_a_doors_fault_at_a_full_store, 507, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_full"], id="a-door-failing-at-a-full-store"),
    ],
)
def test_every_lance_app_answers_a_failure_once(
    name: str, module_path: str, failure: Callable[[], Exception], status: int, code: int, logged: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The handlers and the layers around them answer each failure with its problem body and one record at most, raising
    nothing to the server: the test client raises whatever the app raises past its answer."""
    app = _app(module_path)
    with _probe_route(app):

        @app.get("/_probe_failure")
        async def _raise() -> None:
            raise failure()

        with caplog.at_level(logging.WARNING):
            response = TestClient(app).get("/_probe_failure")
    assert (response.status_code, response.json()["code"]) == (status, code), response.text
    assert response.headers["content-type"].startswith("application/problem+json"), response.headers
    # The real apps are driven without their lifespans, which reach the estate's store, bus and OpenFGA; their answers
    # to a failure take nothing a lifespan builds. Read are the service's own records, under the logger its handlers write
    # to: a catalog request run without its lifespan also records the wires only that lifespan sets.
    assert [record.getMessage() for record in caplog.records if record.name == module_path and record.levelno >= logging.WARNING] == logged


def test_the_catalog_maintenance_gate_answers_inside_the_requests_trace() -> None:
    """The read-only gate answers inside the request's trace, so its 503 names the trace (the problem body's
    ``instance``) an operator correlates the refusal with (ADR 0209)."""
    from catalog.api.signing_gate import COMMIT_IDS_STATE
    from catalog.core.commit_ids import UnkeyedCommitIds
    from catalog.core.config import get_settings
    from lakehouse.governed.signing_key import SIGNING_STATE

    get_settings.cache_clear()
    app = _app("catalog.main")
    client = TestClient(app, raise_server_exceptions=False)
    # The gate reads the setting per request, so flipping it needs no rebuild — and it is put BACK,
    # because `app` is the process-wide catalog app every other test in this run also imports.
    # No lifespan runs here, so the wires the gates in front of this one read are set as a catalog that does not
    # sign sets them (`catalog.main`): no signing holder, and commit ids that need no key.
    wired = {"settings": get_settings().model_copy(update={"maintenance_read_only": True}), SIGNING_STATE: None, COMMIT_IDS_STATE: UnkeyedCommitIds()}
    before = {name: getattr(app.state, name) for name in wired if hasattr(app.state, name)}
    for name, value in wired.items():
        setattr(app.state, name, value)
    try:
        response = client.post("/v1/namespace/x/create", json={}, headers={"traceparent": f"00-{_CALLERS_TRACE}-00f067aa0ba902b7-01"})
    finally:
        for name in wired:
            if name in before:
                setattr(app.state, name, before[name])
            else:
                delattr(app.state, name)
    assert (response.status_code, response.json().get("instance")) == (503, _CALLERS_TRACE), response.text
