"""A lakehouse app that is starting or draining answers `/livez` 200, so it is not restarted, and `/readyz` 503, so it gets no traffic.

Once started, `/readyz` answers from its dependencies.
"""

import asyncio
import logging
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader

from lakehouse.process import health, probe_server
from lakehouse.process.health import Dependency, HealthWatch
from lakehouse.process.lifecycle import mark_draining, mark_started
from lakehouse.process.supervision import Supervisor
from lakehouse.schemas.health import Readiness, ReadinessStatus
from lakehouse.service_app.factory import build_service_app
from tests.ended_traces import ended_traces
from tests.exported_points import Exported
from tests.loopback import free_ports


async def _ready(_request: Request) -> Readiness:
    return Readiness(status=ReadinessStatus.ready)


def _unstarted(_app: FastAPI) -> None:
    """A lifespan that has not reached the point where the service marks itself started."""


def _draining(app: FastAPI) -> None:
    mark_started(app)
    mark_draining(app)


@pytest.mark.parametrize(
    ("lifecycle", "readiness"),
    [
        pytest.param(_unstarted, "starting", id="not-yet-started"),
        pytest.param(_draining, "shutting_down", id="draining"),
    ],
)
def test_a_lakehouse_app_is_alive_and_not_ready_until_it_has_started_and_while_it_drains(lifecycle: Callable[[FastAPI], None], readiness: str) -> None:
    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        lifecycle(app)
        yield

    app = build_service_app(
        title="t",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_lifespan,
        log=logging.getLogger("t"),
        ready_check=_ready,
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    with TestClient(app) as client:
        alive = client.get("/livez")
        ready = client.get("/readyz")

    assert (alive.status_code, alive.json()) == (200, {"status": "ok"})
    assert (ready.status_code, ready.json()) == (503, {"status": readiness, "components": {}})


def test_a_process_whose_own_liveness_fails_answers_the_declared_body_at_503() -> None:
    """A stalled process answers `/livez` with the `Liveness` model its schema declares, naming its state."""

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        mark_started(app)
        yield

    app = build_service_app(
        title="t",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_lifespan,
        log=logging.getLogger("t"),
        ready_check=_ready,
        live_check=lambda: False,
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    with TestClient(app) as client:
        alive = client.get("/livez")

    assert (alive.status_code, alive.json()) == (503, {"status": "stalled"})
    assert app.openapi()["paths"]["/livez"]["get"]["responses"]["503"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Liveness"}


async def _answers() -> None:
    return None


async def _does_not_answer() -> None:
    raise ConnectionError("no answer")


@pytest.mark.parametrize(
    ("ridden_answers", "answered"),
    [
        pytest.param(True, {"status": "ready", "components": {"needed": "healthy", "ridden": "healthy"}}, id="every-dependency-answers"),
        pytest.param(False, {"status": "degraded", "components": {"needed": "healthy", "ridden": "unavailable"}}, id="one-it-rides-through-does-not"),
    ],
)
def test_a_started_lakehouse_app_stays_in_rotation_while_a_dependency_it_rides_through_does_not_answer(
    ridden_answers: bool, answered: dict[str, object]
) -> None:
    dependencies = [
        Dependency(name="needed", read=_answers, required=True),
        Dependency(name="ridden", read=_answers if ridden_answers else _does_not_answer, required=False),
    ]
    watch = HealthWatch(dependencies)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        for dependency in dependencies:
            await watch.check(dependency)
        mark_started(app)
        yield

    async def _watched(_request: Request) -> Readiness:
        return watch.readiness()

    app = build_service_app(
        title="t",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_lifespan,
        log=logging.getLogger("t"),
        ready_check=_watched,
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    with TestClient(app) as client:
        ready = client.get("/readyz")

    assert (ready.status_code, ready.json()) == (200, answered)


@pytest.mark.asyncio
async def test_a_dependencys_reads_leave_no_trace(dex_issuer: Any) -> None:
    """Each is read every few seconds in every pod, so their traces would outnumber those of the work."""
    async with httpx.AsyncClient(base_url=dex_issuer.issuer) as client:
        dependency = Dependency(name="issuer", read=partial(client.get, "/keys"), required=True)
        watch = HealthWatch([dependency])
        with ended_traces() as traces:
            await watch.check(dependency)
            read = [root.name for root in traces.roots()]
            await client.get("/keys")
            asked_for_itself = [root.name for root in traces.roots()]

    assert (watch.answering("issuer"), read, asked_for_itself) == (True, [], ["GET"])


@pytest.mark.asyncio
async def test_whether_each_dependency_answers_is_exported_from_the_start_of_its_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gauge ages an answer as `/readyz` does: a blocked event loop reads nothing and would leave the last good one standing."""
    exported, now = Exported(), [0.0]
    monkeypatch.setattr(health, "_gauge", health.AnsweringGauge(exported.meter))
    read = asyncio.Event()

    async def _refuses() -> None:
        read.set()
        raise ConnectionError("no answer")

    watch = HealthWatch(
        [Dependency(name="needed", read=_answers, required=True), Dependency(name="ridden", read=_refuses, required=False)], clock=lambda: now[0]
    )
    async with Supervisor() as loops:
        watch.watch(loops)
        at_first = exported.points("dependency.answering")
        await asyncio.wait_for(read.wait(), timeout=10)
        once_read = exported.points("dependency.answering")
        now[0] += 3600.0
        once_the_loop_is_blocked = exported.points("dependency.answering")

    def answers(needed: int) -> list[tuple[dict[str, object], int | float]]:
        return [({"dependency": "needed"}, needed), ({"dependency": "ridden"}, 0)]

    assert (at_first, once_read, once_the_loop_is_blocked) == (answers(0), answers(1), answers(0))


@contextmanager
def _probed_on(port: int) -> Generator[Callable[[], Callable[[], None]]]:
    """A started app whose probes are on `port`; the call it yields blocks its serving loop until the block ends, or until the
    call it answers with."""

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncGenerator[None]:
        mark_started(app)
        yield

    held, release = threading.Event(), threading.Event()

    async def _block() -> None:
        held.set()
        release.wait(timeout=30)

    app = build_service_app(
        title="t",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=_lifespan,
        log=logging.getLogger("t"),
        ready_check=_ready,
        probes_port=port,
        max_body_bytes=1024,
        request_deadline_seconds=30.0,
    )
    with TestClient(app) as client:
        portal = client.portal
        assert portal is not None

        def hold() -> Callable[[], None]:
            portal.start_task_soon(_block)
            assert held.wait(timeout=10), "the serving loop never took the blocking call"
            return release.set

        try:
            yield hold
        finally:
            release.set()


def test_a_probe_on_the_probes_port_is_answered_while_the_serving_loop_is_held() -> None:
    (port,) = free_ports(1)

    with _probed_on(port) as hold:
        hold()
        ready = httpx.get(f"http://127.0.0.1:{port}/readyz", timeout=1.0)

    assert (ready.status_code, ready.json()) == (200, {"status": "ready", "components": {}})


def _delays(reader: InMemoryMetricReader) -> HistogramDataPoint:
    """How late each beat of the loop came, as exported."""
    data = reader.get_metrics_data()
    assert data is not None, "nothing was exported"
    (point,) = [
        point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "eventloop.delay"
        for point in metric.data.data_points
        if isinstance(point, HistogramDataPoint)
    ]
    return point


def test_liveness_on_the_probes_port_fails_while_the_serving_loop_is_held_and_the_delay_is_exported_once_it_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The probes port has its own loop, so it can only tell that the serving loop hangs by that loop's beat."""
    monkeypatch.setattr(probe_server, "BEAT_SECONDS", 0.02)
    monkeypatch.setattr(probe_server, "STALE_SECONDS", 0.5)
    reader = InMemoryMetricReader()
    monkeypatch.setattr(probe_server, "_DELAY", probe_server._delay_histogram(MeterProvider(metric_readers=[reader]).get_meter("lance.app")))
    (port,) = free_ports(1)

    def livez() -> tuple[int, dict[str, str]]:
        answer = httpx.get(f"http://127.0.0.1:{port}/livez", timeout=1.0)
        return answer.status_code, answer.json()

    def once(status: int) -> tuple[int, dict[str, str]]:
        """The first answer with `status`, or the last one when the wait runs out."""
        deadline = time.monotonic() + 10
        while (answer := livez())[0] != status and time.monotonic() < deadline:
            pass
        return answer

    with _probed_on(port) as hold:
        turning = [livez() for _ in range(5)]
        let_go = hold()
        held = once(503)
        let_go()
        freed = once(200)
        delays = _delays(reader)

    assert (turning, held, freed) == ([(200, {"status": "ok"})] * 5, (503, {"status": "stalled"}), (200, {"status": "ok"}))
    # A beat on time is late by less than the pause between two, and the held one by the half second that failed liveness.
    assert delays.min < 0.02 < 0.4 < delays.max
