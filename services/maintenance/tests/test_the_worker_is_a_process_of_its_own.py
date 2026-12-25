"""The maintenance worker serves no API, only its probes, which follow its life.

Its liveness must hold while it drains, or Kubernetes would kill the container before its last pass is done.
"""

import asyncio
import signal
import socket
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from tests.secret_store_double import SecretStoreDouble

from lakehouse.events.bus import BusSettings
from lakehouse.governed.signing_key import SIGNING_STATE
from lakehouse.process.lifecycle import mark_draining, mark_started
from lakehouse.process.supervision import EndProcess, Supervisor, end_process
from maintenance import worker
from maintenance.core.config import MaintenanceSettings, get_settings
from maintenance.services.queue import TaskQueue


#: The bus the deployed settings name, which nothing here answers.
_BUS = {"RASK_BUS_URL": "nats://bus:4222", "RASK_BUS_USER": "maintenance-worker"}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _answers(port: int) -> tuple[int, int, str]:
    live = httpx.get(f"http://127.0.0.1:{port}/livez", timeout=5)
    ready = httpx.get(f"http://127.0.0.1:{port}/readyz", timeout=5)
    return live.status_code, ready.status_code, ready.json()["status"]


@pytest.fixture
def store_pair(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A key pair for the store, without which a start stops before the step under test."""
    for name in ("MAINTENANCE_S3_ACCESS_KEY_ID", "MAINTENANCE_S3_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_the_workers_probes_follow_its_life_and_liveness_holds_through_the_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    port = _free_port()

    # No worker runs here, so the test declares, as a start does, that this process signs nothing.
    monkeypatch.setattr(worker.app.state, SIGNING_STATE, None, raising=False)
    with worker.serving_probes(port):
        starting = _answers(port)
        mark_started(worker.app)
        running = _answers(port)
        mark_draining(worker.app)
        draining = _answers(port)

    assert (starting, running, draining) == ((200, 503, "starting"), (200, 200, "ready"), (200, 503, "shutting_down"))
    with pytest.raises(httpx.TransportError):
        httpx.get(f"http://127.0.0.1:{port}/livez", timeout=2)


@pytest.mark.usefixtures("store_pair")
def test_a_worker_with_no_bus_to_take_tasks_from_does_not_start() -> None:
    settings = MaintenanceSettings.model_validate({})

    with pytest.raises(RuntimeError, match="names no bus"):
        asyncio.run(asyncio.wait_for(worker.run(settings, asyncio.Event()), timeout=20))


def test_a_worker_in_a_read_only_window_takes_no_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_url: str, secret_store: SecretStoreDouble) -> None:
    """The worker connects to no bus, so every task stays queued until the window ends. It still answers ready.

    The bus here never answers, so a worker that dialled it would hang while starting. Without a bus it needs no secret
    either, so it does not log in to the secret store.
    """
    dialled: list[str] = []
    # The whole process shares `worker.app`, and another test may have declared a signer on it.
    monkeypatch.delattr(worker.app.state, SIGNING_STATE, raising=False)
    port = _free_port()
    # The probes are asked over a real socket, which the double of the secret store must let through.
    secret_store.router.route(host="127.0.0.1").pass_through()

    async def _bus(bus: BusSettings, *, loops: Supervisor, end: EndProcess = end_process) -> TaskQueue:
        dialled.append(bus.url)
        await asyncio.Event().wait()
        raise AssertionError(f"{bus.user} connected")

    monkeypatch.setattr(TaskQueue, "connect", _bus)
    (token := tmp_path / "token").write_text("a projected token")
    monkeypatch.setenv("MAINTENANCE_S3_WEB_IDENTITY_TOKEN_FILE", str(token))
    monkeypatch.setenv("MAINTENANCE_S3_STS_ENDPOINT", moto_url)
    settings = MaintenanceSettings.model_validate({"s3_bucket": "b", "bus": _BUS, "read_only": True})

    async def _run() -> tuple[bool, tuple[int, int, str]]:
        stop = asyncio.Event()
        running = asyncio.create_task(asyncio.wait_for(worker.run(settings, stop), timeout=20))
        held = (0, 0, "")
        while held[2] != "ready" and not running.done():
            await asyncio.sleep(0.01)
            held = await asyncio.to_thread(_answers, port)
        stop.set()
        return await running, held

    with worker.serving_probes(port):
        ran, held = asyncio.run(_run())

    assert (ran, held, dialled, secret_store.login.call_count) == (True, (200, 200, "ready"), [], 0)


async def _never_starts(_settings: MaintenanceSettings, _stop: asyncio.Event, _started: asyncio.Event) -> None:
    """A start that never ends, as when the bus is down: nats-py retries its first connection for ever."""
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("stop_after", "allowed", "ends"),
    [
        pytest.param(0.5, 30.0, None, id="asked-to-stop-it-stops-there"),
        pytest.param(None, 0.5, TimeoutError, id="left-alone-it-ends-at-its-bound"),
    ],
)
def test_a_worker_whose_start_never_finishes_does_not_wait_for_it(
    monkeypatch: pytest.MonkeyPatch, stop_after: float | None, allowed: float, ends: type[Exception] | None
) -> None:
    """Otherwise a stopped pod would use up its whole grace period, and one left alone would never be ready nor restart."""
    monkeypatch.setattr(worker, "_work", _never_starts)
    monkeypatch.setattr(worker, "START_SECONDS", allowed)

    async def _run() -> float:
        stop = asyncio.Event()
        if stop_after is not None:
            asyncio.get_running_loop().call_later(stop_after, stop.set)
        began = time.monotonic()
        await asyncio.wait_for(worker.run(MaintenanceSettings.model_construct(), stop), timeout=20)
        return time.monotonic() - began

    if ends is None:
        assert asyncio.run(_run()) < 5
    else:
        with pytest.raises(ends, match="did not start"):
            asyncio.run(_run())


def _polled(port: int, wanted: tuple[int, int, str], process: subprocess.Popen[str], seconds: float = 30.0) -> tuple[int, int, str] | None:
    """The probes' answer once it is `wanted`, or the last one when the process ends or the time is up."""
    deadline, last = time.monotonic() + seconds, None
    while process.poll() is None and time.monotonic() < deadline:
        try:
            last = _answers(port)
        except httpx.TransportError:
            last = None
        if last == wanted:
            return last
        time.sleep(0.05)
    return last


@pytest.mark.parametrize(
    ("started", "code"),
    [
        pytest.param(True, 0, id="a-running-worker-drains-with-its-probes-up"),
        pytest.param(False, 0, id="one-stopped-while-starting-ends-without-waiting-for-its-start"),
    ],
)
def test_the_process_under_sigterm_keeps_its_probes_up_until_it_is_done_and_exits_clean(tmp_path: Path, started: bool, code: int) -> None:
    """The process runs the worker's own `main`, with the work replaced. A running worker drains until the test lets it go.
    One that is still starting has a step running in a thread, which it cannot cancel and must not wait for."""
    port, gate, entered = _free_port(), tmp_path / "let-go", tmp_path / "entered"
    script = tmp_path / "drains.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import asyncio, os, pathlib, threading, time
            os.environ["MAINTENANCE_WORKER_PORT"] = "{port}"
            from lakehouse.governed.signing_key import attach_signing
            from lakehouse.process.lifecycle import mark_draining, mark_started
            from maintenance import worker

            async def drains(settings, stop):
                pathlib.Path({str(entered)!r}).touch()
                attach_signing(worker.app, None)
                mark_started(worker.app)
                await stop.wait()
                mark_draining(worker.app)
                while not pathlib.Path({str(gate)!r}).exists():
                    await asyncio.sleep(0.05)
                return True

            async def stopped_while_starting(settings, stop):
                threading.Thread(target=time.sleep, args=(120,)).start()
                pathlib.Path({str(entered)!r}).touch()
                await stop.wait()
                return False

            worker.run = drains if {started!r} else stopped_while_starting
            worker.main()
            """
        )
    )
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)  # noqa: S603 — this test's own script
    try:
        up = _polled(port, (200, 200, "ready") if started else (200, 503, "starting"), process)
        # The probes answer before the worker handles SIGTERM. A signal sent that early would kill the process outright.
        deadline = time.monotonic() + 30
        while not entered.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        process.send_signal(signal.SIGTERM)
        draining = _polled(port, (200, 503, "shutting_down"), process) if started else None
        gate.touch()
        ended = process.wait(timeout=20)
    finally:
        process.kill()

    assert (up, draining, ended) == ((200, 200, "ready"), (200, 503, "shutting_down"), code) if started else (up, ended) == ((200, 503, "starting"), code)
