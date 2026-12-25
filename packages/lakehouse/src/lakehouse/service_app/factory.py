"""The factory every lakehouse service's FastAPI app is built by, so each has the same layers in the same order.

`build_service_app` lists the layers. Moving one changes what the others can answer, log or trace (ADR 0203).
"""

import logging
import os
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Final, override

from fastapi import APIRouter, FastAPI
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute, iter_route_contexts
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.system_metrics import SystemMetricsInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from starlette.middleware import Middleware
from starlette.types import ASGIApp, Receive, Scope, Send

from lakehouse.governed.audit import configure_audit
from lakehouse.problems.ns_errors import install_problem_handlers
from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from lakehouse.process.draining import arm_drain_on_sigterm
from lakehouse.process.log_handler import setup_logging
from lakehouse.process.probe_server import serving_beside
from lakehouse.process.probes import LiveCheck, ReadyCheck, make_probes_router
from lakehouse.process.supervision import FLUSH_SECONDS, flush_telemetry
from lakehouse.service_app import thread_pool
from lakehouse.service_app.body_limit import BodySizeLimitMiddleware, BulkBodies
from lakehouse.service_app.deadline import RequestDeadlineMiddleware
from lakehouse.service_app.no_store import NoStoreMiddleware
from lakehouse.service_app.outage_answer import StoreOutageMiddleware
from lakehouse.service_app.panic_catcher import PanicCatcherMiddleware


#: Lance's switch for the migrations a read commits, which Lance reads at each call.
_AUTO_MIGRATION: Final = "LANCE_AUTO_MIGRATION"


def _forbid_migrations_on_read() -> None:
    """Keep every Lance read in this process from committing to the table it reads, whatever the environment says.

    Left on, a read that finds outdated metadata or overlapping index segments commits a migration (pylance 13.0.0), a write
    no door judged. Switched off, such a read may raise.
    """
    os.environ[_AUTO_MIGRATION] = "false"


# Both URLs are relative, because a service is published under a prefix it is never told.
#: The schema's one server, relative to where the schema was fetched from.
_SERVED_BESIDE_THE_SCHEMA: Final = "."

#: The schema as each docs page names it.
_SCHEMA_BESIDE_THE_PAGE: Final = "openapi.json"


class _UncachedApp(FastAPI):
    """A FastAPI app whose every answer passes `NoStoreMiddleware`, the 500 of an unhandled exception included.

    Starlette answers that 500 outside every layer `add_middleware` installs, so the layer goes around the app's own entry
    point. It cannot go around the middleware stack: OpenTelemetry's instrumentation refuses a stack whose outermost layer is
    not Starlette's error layer, and then traces nothing.
    """

    #: The caller's layers around the entry point, outermost first.
    entry_middleware: Sequence[Middleware] = ()

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["app"] = self  # Starlette's own entry sets it, but only inside these layers
        app: ASGIApp = NoStoreMiddleware(super().__call__)
        for layer in reversed(self.entry_middleware):
            app = layer.cls(app, *layer.args, **layer.kwargs)
        await app(scope, receive, send)


#: The URL of a probe, which is not traced. It must match whole, since a project or a table may be named `livez`, and hold no
#: comma, on which the instrumentation splits it.
_PROBE_URL: Final = r"^https?://[^/]*/(livez|readyz)$"


def _trace_every_request(app: FastAPI) -> None:
    """Run every request of `app` but a probe's in a trace, whose id joins its records (ADR 0209).

    A process not launched by `opentelemetry-instrument` gets a tracer provider with no exporter, which makes ids and sends
    nothing.
    """
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(TracerProvider())
    # The mark the instrumentation (0.66b2) sets on an app it has instrumented; it offers no public answer for one app.
    if not getattr(app, "_is_instrumented_by_opentelemetry", False):
        FastAPIInstrumentor.instrument_app(app, excluded_urls=_PROBE_URL, exclude_spans=["receive", "send"])


#: What a process says of itself, each figure with the states it is split by. The instrumentation's own default (0.66b2) also
#: reads the whole host, which is the node's to report.
_PROCESS_FIGURES: Final[frozendict[str, list[str] | None]] = frozendict(
    {
        "process.memory.usage": None,
        "process.cpu.time": ["user", "system"],
        "process.thread.count": None,
        "process.open_file_descriptor.count": None,
        "cpython.gc.collections": None,
    }
)


def _measure_the_process() -> None:
    """Export this process's memory, processor time, threads, open files and garbage collections. Later calls do nothing."""
    instrumentor = SystemMetricsInstrumentor(config=dict(_PROCESS_FIGURES))
    if not instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.instrument()


def _served(
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]], ready_check: ReadyCheck, *, probes_port: int | None, request_threads: int | None
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """`lifespan` with the request thread pool bounded, the probes served beside it, and the drain armed while it serves.

    The previous SIGTERM handler is put back before the service's lifespan is torn down, so the drain flag is only ever set
    while everything the service holds is still open. The telemetry is flushed last, so that it holds the teardown's own:
    uvicorn (0.54.0) ends its process by the SIGTERM it took, which runs no exit hook of the SDK.
    """

    @asynccontextmanager
    async def serving(app: FastAPI) -> AsyncGenerator[None]:
        try:
            thread_pool.watch(request_threads)
            async with lifespan(app), _probes_beside(app, ready_check, probes_port):
                disarm = arm_drain_on_sigterm(app)
                try:
                    yield
                finally:
                    disarm()
        finally:
            flush_telemetry(FLUSH_SECONDS)  # it may block the loop, on which nothing is left to run

    return serving


@asynccontextmanager
async def _probes_beside(app: FastAPI, ready_check: ReadyCheck, port: int | None) -> AsyncGenerator[None]:
    """Serve the probes on `port` during the block; do nothing without a port."""
    if port is None:
        yield
        return
    async with serving_beside(app, ready_check, port):
        yield


def _operation_name(route: APIRoute) -> str:
    """The operation's name, from its route function's: `create_table_tag` is `CreateTableTag`, as the spec spells its own.

    A generated client names its methods by it, so renaming a route function renames a method of every client.
    """
    return "".join(word.capitalize() for word in route.name.split("_"))


def _require_one_operation_a_name(app: FastAPI) -> None:
    """Refuse an app two of whose operations share a name; FastAPI only warns, and a generated client keeps one of them."""
    doors: defaultdict[str, list[str]] = defaultdict(list)
    for route in iter_route_contexts(app.routes):
        if isinstance(route.original_route, APIRoute) and route.include_in_schema:
            doors[route.unique_id] += [f"{method} {route.path_format}" for method in sorted(route.methods or ())]
    if shared := [f"{name}: {', '.join(at)}" for name, at in doors.items() if len(at) > 1]:
        raise ValueError(f"operations sharing a name, so rename a route function: {'; '.join(shared)}")


def _mount_docs(app: FastAPI) -> None:
    """Serve `/docs` and `/redoc`, each fetching the schema beside itself."""

    async def swagger() -> HTMLResponse:
        return get_swagger_ui_html(openapi_url=_SCHEMA_BESIDE_THE_PAGE, title=f"{app.title} - Swagger UI")

    async def redoc() -> HTMLResponse:
        return get_redoc_html(openapi_url=_SCHEMA_BESIDE_THE_PAGE, title=f"{app.title} - ReDoc")

    app.add_api_route("/docs", swagger, methods=["GET"], include_in_schema=False)
    app.add_api_route("/redoc", redoc, methods=["GET"], include_in_schema=False)


def build_service_app(
    *,
    title: str,
    version: str = "0.1.0",
    docs_enabled: bool,
    audit_enabled: bool,
    lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]],
    log: logging.Logger,
    ready_check: ReadyCheck,
    max_body_bytes: int,
    request_deadline_seconds: float,
    bulk_bodies: BulkBodies | None = None,
    live_check: LiveCheck | None = None,
    probes_port: int | None = None,
    request_threads: int | None = None,
    routers: Sequence[APIRouter] = (),
    inner_middleware: Sequence[Middleware] = (),
    outer_middleware: Sequence[Middleware] = (),
    undeadlined_middleware: Sequence[Middleware] = (),
    entry_middleware: Sequence[Middleware] = (),
) -> FastAPI:
    """Build one lakehouse service's app, with the probes at its root; `ValueError` when two operations share a name.

    A request passes these layers, outermost first:

    1. `entry_middleware`. It runs before the trace starts, so it may change the path the span is named by, and should
       answer nothing.
    2. `NoStoreMiddleware`, which keeps every answer out of caches.
    3. The request's trace.
    4. `PanicCatcherMiddleware`, which answers a native library's panic.
    5. `StoreOutageMiddleware`, which answers an object store that is out or full.
    6. `undeadlined_middleware`. It may pass a request on to a process whose own deadline and limits judge it.
    7. `RequestDeadlineMiddleware`. A door that runs on past its deadline still holds what `outer_middleware` gave it.
    8. `outer_middleware`.
    9. `BodySizeLimitMiddleware`.
    10. `inner_middleware`.

    Args:
        title: The service's name in its schema.
        version: The version in its schema.
        docs_enabled: Whether `/docs`, `/redoc` and `/openapi.json` are served.
        audit_enabled: Whether the audit trail is kept.
        lifespan: The service's own lifespan.
        log: The service's logger, which its unhandled errors are recorded under.
        ready_check: What `/readyz` answers once the service has started.
        max_body_bytes: The largest request body.
        request_deadline_seconds: How long a request may take to begin its answer.
        bulk_bodies: The routes held to a larger body, and its size.
        live_check: What `/livez` answers, for a process whose probes run on another loop than its work.
        probes_port: A port to serve the probes on from a thread of their own, besides the serving port.
        request_threads: The most threads blocking calls of requests run on at once; anyio's 40 when unset.
        routers: The service's routers.
        inner_middleware: Pure ASGI layers inside every other, outermost last.
        outer_middleware: Layers between the deadline and the body limit, outermost last.
        undeadlined_middleware: Layers between the store's outage answer and the deadline, outermost last. Each bounds its own wait.
        entry_middleware: Layers around the app's entry point, outermost first.
    """
    setup_logging()
    configure_audit(enabled=audit_enabled)
    _forbid_migrations_on_read()
    _measure_the_process()
    app = _UncachedApp(
        title=title,
        version=version,
        telemetry=FRAMEWORK_TELEMETRY_OFF,
        lifespan=_served(lifespan, ready_check, probes_port=probes_port, request_threads=request_threads),
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_enabled else None,
        servers=[{"url": _SERVED_BESIDE_THE_SCHEMA}],
        generate_unique_id_function=_operation_name,
    )
    app.entry_middleware = tuple(entry_middleware)
    if docs_enabled:
        _mount_docs(app)
    install_problem_handlers(app, log)
    # Each layer added goes outside those added before it.
    for layer in inner_middleware:
        app.add_middleware(layer.cls, *layer.args, **layer.kwargs)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=max_body_bytes, bulk=bulk_bodies)
    for layer in outer_middleware:
        app.add_middleware(layer.cls, *layer.args, **layer.kwargs)
    app.add_middleware(RequestDeadlineMiddleware, seconds=request_deadline_seconds, log=log)
    for layer in undeadlined_middleware:
        app.add_middleware(layer.cls, *layer.args, **layer.kwargs)
    app.add_middleware(StoreOutageMiddleware, log=log)
    app.add_middleware(PanicCatcherMiddleware, log=log)
    _trace_every_request(app)
    for router in routers:
        app.include_router(router)
    app.include_router(make_probes_router(ready_check, live_check))
    _require_one_operation_a_name(app)
    return app


__all__ = ["build_service_app"]
