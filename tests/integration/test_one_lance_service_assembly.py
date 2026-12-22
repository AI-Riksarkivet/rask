"""What `lakehouse.service_app.factory` gives every service it builds: a trace, a body cap and one answer per failure."""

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
    """Take away again any route the block adds to `app`.

    The whole test process shares the app, so a route left behind would show in the schema other tests read.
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


#: The trace id a caller sends.
_CALLERS_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


@pytest.mark.parametrize(
    ("name", "module_path", "sent"),
    [
        *[pytest.param(name, module, None, id=f"{name}-no-trace-sent") for name, module in LANCE_APPS],
        *[
            pytest.param(name, module, f"00-{_CALLERS_TRACE}-00f067aa0ba902b7-01", id=f"{name}-the-callers-trace")
            for name, module in LANCE_APPS
            if name != "catalog"
        ],
    ],
)
def test_every_lance_app_runs_each_request_in_a_trace(name: str, module_path: str, sent: str | None) -> None:
    """The trace id is the only correlation id, so a request has one even when nothing exports traces."""
    app = _app(module_path)
    with _probe_route(app):

        @app.get("/_probe_trace")
        async def _trace() -> dict[str, str | None]:
            return {"trace": current_trace_id()}

        trace_id = TestClient(app, raise_server_exceptions=False).get("/_probe_trace", headers={"traceparent": sent} if sent else {}).json()["trace"]
    assert (trace_id == _CALLERS_TRACE) if sent else (trace_id is not None and len(trace_id) == 32), trace_id


_CATALOG, _MAINTENANCE = (row[1] for row in LANCE_APPS)
#: One byte over the catalog's limit for a JSON body (`LANCE_MAX_JSON_BODY_BYTES`, 8 MiB) and far below the one for Arrow.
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
    """The `Content-Length` alone is enough to refuse. A JSON body has the lower limit because it is parsed on the event loop."""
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


#: What Lance says when the object store does not answer.
_STORE_DID_NOT_ANSWER = "LanceError(IO): Generic S3 error: error sending request for url (http://store:9000/b/t.lance/_versions/1.manifest)"


def _a_guards_refusal() -> Exception:
    """A door's own 503 for a store that did not answer, with the store's error as its cause."""
    refusal = ServiceUnavailableError("the object store did not answer reading the record, so nothing was changed")
    refusal.__cause__ = OSError(_STORE_DID_NOT_ANSWER)
    return refusal


#: What pylance says when RustFS 1.0.3 refuses a write because the bucket is at its quota.
_STORE_IS_FULL = (
    "LanceError(IO): single PUT of t/data/0011.lance failed after 3.787728ms (4000491 bytes, LANCE_INITIAL_UPLOAD_SIZE=5242880 bytes, "
    "LANCE_UPLOAD_CONCURRENCY=10): Generic S3 error: Error performing PUT http://store:9000/b/t/data/0011.lance in 1.721584ms - Server returned "
    'non-2xx status code: 400 Bad Request: <?xml version="1.0" encoding="UTF-8"?><Error><Code>InvalidRequest</Code><Message>Bucket quota '
    "exceeded. Current usage: 1000787 bytes, limit: 1048576 bytes</Message></Error>"
)


def _a_doors_fault_at_a_full_store() -> Exception:
    """A door's own 500 for a failed write, with the full store's refusal as its cause."""
    fault = InternalError("the write failed")
    fault.__cause__ = OSError(_STORE_IS_FULL)
    return fault


@pytest.mark.parametrize(("name", "module_path"), LANCE_APPS, ids=[row[0] for row in LANCE_APPS])
@pytest.mark.parametrize(
    ("failure", "status", "code", "logged"),
    [
        pytest.param(lambda: UnauthenticatedError("expired token"), 401, int(ErrorCode.UNAUTHENTICATED), [], id="a-lance-error"),
        pytest.param(lambda: OSError(_STORE_DID_NOT_ANSWER), 503, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_unavailable"], id="a-store-outage"),
        pytest.param(_a_guards_refusal, 503, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_unavailable"], id="a-door-naming-the-outage"),
        # A full store is not the service's fault, even where the door raised a 500 for it.
        pytest.param(lambda: OSError(_STORE_IS_FULL), 507, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_full"], id="a-store-at-its-quota"),
        pytest.param(_a_doors_fault_at_a_full_store, 507, int(ErrorCode.SERVICE_UNAVAILABLE), ["object_store_full"], id="a-door-failing-at-a-full-store"),
    ],
)
def test_every_lance_app_answers_a_failure_once(
    name: str, module_path: str, failure: Callable[[], Exception], status: int, code: int, logged: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """An exception raised past the answer would be logged again by the server. The test client raises it here instead."""
    app = _app(module_path)
    with _probe_route(app):

        @app.get("/_probe_failure")
        async def _raise() -> None:
            raise failure()

        with caplog.at_level(logging.WARNING):
            response = TestClient(app).get("/_probe_failure")
    assert (response.status_code, response.json()["code"]) == (status, code), response.text
    assert response.headers["content-type"].startswith("application/problem+json"), response.headers
    # The apps run without their lifespan, which would need a store, a bus and OpenFGA. The catalog then also logs what
    # its lifespan did not set, under other loggers.
    assert [record.getMessage() for record in caplog.records if record.name == module_path and record.levelno >= logging.WARNING] == logged


def test_the_catalog_maintenance_gate_answers_inside_the_requests_trace() -> None:
    """The 503 of a read-only catalog names the trace in `instance`, so an operator can find the request in the logs."""
    from catalog.api.signing_gate import COMMIT_IDS_STATE
    from catalog.core.commit_ids import UnkeyedCommitIds
    from catalog.core.config import get_settings
    from lakehouse.governed.signing_key import SIGNING_STATE

    get_settings.cache_clear()
    app = _app("catalog.main")
    client = TestClient(app, raise_server_exceptions=False)
    # The gates read this state on each request. The lifespan, which does not run here, sets the last two like this for a
    # catalog that does not sign. All are put back, because the test process shares the app.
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
