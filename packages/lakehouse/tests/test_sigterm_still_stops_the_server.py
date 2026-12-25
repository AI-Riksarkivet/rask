"""SIGTERM still stops the server once the drain is armed on it ([[LH-183]]).

`arm_drain_on_sigterm` takes SIGTERM over from whatever held it. Under uvicorn that is
`Server.handle_exit`, installed with `signal.signal` before the lifespan runs and the only thing that
sets `should_exit`. A handler that flips the flag and stops there leaves the process up and draining
for good: `/readyz` answers 503, `/livez` answers 200, the kubelet waits out the grace period and
SIGKILLs, and the lifespan teardown never runs. The maintenance worker's memory recycle is SIGTERM to
self, so on that lane it never recycles at all.

A REAL uvicorn in a child process, because the defect is the handoff between two handlers and an
in-process double of either one cannot see it (resilience.md §1 measured the process still alive 12 s
after SIGTERM with the flag already flipped).
"""

import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from opentelemetry.proto.logs.v1.logs_pb2 import SeverityNumber

from tests.otlp_receiver import otlp_receiver


#: uvicorn's own bound on the drain, passed explicitly so "exits within its graceful timeout" has a number.
_GRACEFUL_S = 5
#: How long the test waits for an exit before calling the process a zombie. Margin over the bound above
#: for interpreter teardown on a loaded CI host.
_EXIT_WITHIN_S = _GRACEFUL_S + 5

#: The loop owns SIGTERM's delivery (asyncio's wakeup-fd trampoline, uvloop's own), so the handoff is proven on
#: both: `auto` resolves to uvloop where `uvicorn[standard]` is installed, and a service that installs plain
#: `uvicorn` runs asyncio.
_EVERY_LOOP = pytest.mark.parametrize("loop", ["asyncio", "uvloop"])

_APP = textwrap.dedent(
    """
    import asyncio
    import logging
    import os
    import signal
    from contextlib import asynccontextmanager

    import httpx
    from fastapi import APIRouter, Request

    from lakehouse.service_app.factory import build_service_app
    from lakehouse.process.lifecycle import is_draining
    from lakehouse.schemas.health import Readiness, ReadinessStatus

    routes = APIRouter()


    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            print(f"TEARDOWN draining={is_draining(app)}", flush=True)
            logging.getLogger("lakehouse.armed").info("torn_down")


    async def ready(_request: Request) -> Readiness:
        return Readiness(status=ReadinessStatus.ready)


    @routes.get("/ping")
    async def ping():
        return {"ok": True}


    @routes.get("/things/{name}")
    async def thing(name: str):
        async with httpx.AsyncClient() as client:
            await client.get(os.environ["DEPENDENCY"])
        logging.getLogger("lakehouse.armed").info("thing_read")
        return {"name": name}


    @routes.get("/slow")
    async def slow(request: Request):
        print("SLOW_STARTED", flush=True)
        await asyncio.sleep(1.5)
        return {"draining": is_draining(request.app)}


    @routes.get("/stuck")
    async def stuck():
        print("STUCK_STARTED", flush=True)
        await asyncio.sleep(120)
        return {"finished": True}


    @routes.post("/leave")
    async def leave():
        os.kill(os.getpid(), signal.SIGTERM)
        return {"acked": True}


    # The lifespan arms nothing: an app the factory builds is drained by the factory.
    app = build_service_app(
        title="armed",
        docs_enabled=False,
        audit_enabled=False,
        lifespan=lifespan,
        log=logging.getLogger("armed"),
        ready_check=ready,
        probes_port=int(os.environ["PROBES_PORT"]) if "PROBES_PORT" in os.environ else None,
        max_body_bytes=1 << 20,
        request_deadline_seconds=300.0,
        routers=[routes],
    )
    """
)


#: A lifespan that arms the drain and then tries to arm it again for a second app in the same process.
_ARMED_TWICE = textwrap.dedent(
    """
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from lakehouse.process.draining import arm_drain_on_sigterm
    from lakehouse.process.lifecycle import is_draining


    @asynccontextmanager
    async def lifespan(app):
        disarm = arm_drain_on_sigterm(app)
        try:
            arm_drain_on_sigterm(FastAPI())
        except RuntimeError as refused:
            print(f"SECOND_ARM_REFUSED {refused}", flush=True)
        try:
            yield
        finally:
            print(f"TEARDOWN draining={is_draining(app)}", flush=True)
            disarm()


    app = FastAPI(lifespan=lifespan)


    @app.get("/ping")
    async def ping():
        return {"ok": True}
    """
)


class _Server:
    """A uvicorn child and the lines it has printed so far."""

    def __init__(self, proc: subprocess.Popen[str], port: int) -> None:
        self.proc = proc
        self.port = port
        self.lines: list[str] = []
        self._pumping = threading.Thread(target=self._pump, daemon=True)
        self._pumping.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def printed(self, marker: str) -> bool:
        return any(marker in line for line in self.lines)

    def wait_for_line(self, marker: str, *, within: float) -> None:
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            if self.printed(marker):
                return
            time.sleep(0.05)
        raise AssertionError(f"the server never printed {marker!r}: {self.lines}")

    def exited_within(self, seconds: float) -> bool:
        try:
            self.proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return False
        # The lines it printed before it exited are all read only once its stdout has ended: read before then, on a
        # loaded host, `lines` lacks the last of them though the process printed them.
        self._pumping.join(timeout=seconds)
        return True


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _uvicorn(tmp_path: Path, loop: str, source: str = _APP, *, launcher: Sequence[str] = (), extra_env: Mapping[str, str] | None = None) -> Generator[_Server]:
    (tmp_path / "armed_app.py").write_text(source, encoding="utf-8")
    port = _free_port()
    env = {key: value for key, value in os.environ.items() if not key.startswith(("RASK_", "OTEL_"))} | dict(extra_env or {})
    proc = subprocess.Popen(
        [
            *launcher,
            sys.executable,
            "-m",
            "uvicorn",
            "armed_app:app",
            "--app-dir",
            str(tmp_path),
            "--port",
            str(port),
            "--loop",
            loop,
            "--http",
            "h11",
            "--timeout-graceful-shutdown",
            str(_GRACEFUL_S),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    server = _Server(proc, port)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                httpx.get(server.url("/ping"), timeout=1)
                break
            except httpx.TransportError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(f"uvicorn never served: {server.lines}") from None
                time.sleep(0.1)
        yield server
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@_EVERY_LOOP
def test_an_external_sigterm_drains_the_in_flight_request_and_then_exits(tmp_path: Path, loop: str) -> None:
    """The kubelet's SIGTERM. The request in flight is answered, answered as draining, and the process
    leaves within uvicorn's graceful bound with its lifespan teardown run."""
    with _uvicorn(tmp_path, loop) as server:
        answer: list[dict[str, bool]] = []
        caller = threading.Thread(target=lambda: answer.append(httpx.get(server.url("/slow"), timeout=15).json()))
        caller.start()
        server.wait_for_line("SLOW_STARTED", within=5)

        server.proc.send_signal(signal.SIGTERM)

        exited = server.exited_within(_EXIT_WITHIN_S)
        caller.join(timeout=5)
        assert exited, f"still alive {_EXIT_WITHIN_S}s after SIGTERM — the drain took the signal and never handed it on: {server.lines}"
        assert answer == [{"draining": True}], f"the in-flight request was not answered as draining: {answer}"
        assert server.printed("TEARDOWN draining=True"), f"the lifespan teardown never ran: {server.lines}"


@pytest.mark.parametrize("loop", ["uvloop"])
def test_sigterm_to_self_acks_the_request_that_sent_it_and_then_exits(tmp_path: Path, loop: str) -> None:
    """The recycle's shape: a handler signals its own process. The response carrying the ack must
    arrive, and then the process must actually leave for Kubernetes to replace it."""
    with _uvicorn(tmp_path, loop) as server:
        answer = httpx.post(server.url("/leave"), timeout=10).json()

        exited = server.exited_within(_EXIT_WITHIN_S)
        assert answer == {"acked": True}, answer
        assert exited, f"a self-SIGTERM left the process up and draining — the recycle cannot recycle: {server.lines}"
        assert server.printed("TEARDOWN draining=True"), f"the lifespan teardown never ran: {server.lines}"


@pytest.mark.parametrize("loop", ["uvloop"])
def test_a_second_arm_in_one_process_is_refused_and_sigterm_still_stops_the_server(tmp_path: Path, loop: str) -> None:
    """A process has one SIGTERM disposition. A second arm would displace the first with a handler whose
    `previous` is the loop's own no-op trampoline, so SIGTERM would be handed to nothing: swallowed, and the
    process up and draining until SIGKILL. The second arm is refused, and the first still hands SIGTERM on."""
    with _uvicorn(tmp_path, loop, _ARMED_TWICE) as server:
        server.proc.send_signal(signal.SIGTERM)

        exited = server.exited_within(_EXIT_WITHIN_S)
        assert exited, f"still alive {_EXIT_WITHIN_S}s after SIGTERM — a second arm swallowed it: {server.lines}"
        assert server.printed("SECOND_ARM_REFUSED"), f"the second arm was not refused: {server.lines}"
        assert server.printed("TEARDOWN draining=True"), f"the lifespan teardown never ran: {server.lines}"


def test_an_async_request_that_outlives_the_bound_is_cancelled_and_the_teardown_runs(tmp_path: Path) -> None:
    """The chart renders `--timeout-graceful-shutdown` so the lifespan teardown runs before the kubelet's
    SIGKILL (`tests/chart/test_uvicorn_drains_inside_its_pods_grace_period.py`). That holds only if uvicorn
    still applies its bound once the drain has handed it SIGTERM: at the bound it cancels the async request
    still running, and then runs the lifespan teardown.

    The bound reaches async work only. A request running in a thread (Starlette's `run_in_threadpool`) is
    not interrupted by it and ends by returning or by the kubelet's SIGKILL, so when the PROCESS leaves is
    not this test's claim: here it leaves by uvicorn's closing re-raise of SIGTERM, which a PID 1 does not
    get (`chart/values.yaml` `lifecycle`)."""
    # One loop: the bound and its cancel are uvicorn's own, and the loop-dependent handoff is proven on both above.
    with _uvicorn(tmp_path, "uvloop") as server:
        outcome: list[str] = []

        def _call() -> None:
            try:
                outcome.append(f"answered {httpx.get(server.url('/stuck'), timeout=30).status_code}")
            except httpx.TransportError as exc:
                outcome.append(f"cut off: {type(exc).__name__}")

        caller = threading.Thread(target=_call)
        caller.start()
        server.wait_for_line("STUCK_STARTED", within=5)

        server.proc.send_signal(signal.SIGTERM)

        server.wait_for_line("TEARDOWN draining=True", within=_EXIT_WITHIN_S)
        caller.join(timeout=5)
        cancelled = [index for index, line in enumerate(server.lines) if "timeout graceful shutdown exceeded" in line]
        torn_down = next(index for index, line in enumerate(server.lines) if "TEARDOWN draining=True" in line)
        assert cancelled and cancelled[0] < torn_down, f"uvicorn did not cancel the request at its bound before the teardown: {server.lines}"
        assert outcome and not outcome[0].startswith("answered 200"), f"the stuck request finished instead of being cancelled: {outcome}"


#: The environment the chart starts an instrumented service with (`lance.otelEnv`), less the gateway's address and token.
_EXPORTING = {
    "OTEL_SERVICE_NAME": "armed",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
    "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
    "OTEL_TRACES_EXPORTER": "otlp",
    "OTEL_METRICS_EXPORTER": "otlp",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_METRIC_EXPORT_INTERVAL": "15000",
    "OTEL_TRACES_SAMPLER": "always_on",
    "OTEL_PROPAGATORS": "tracecontext",
    "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS": "fastapi,sqlalchemy,system_metrics",
    "OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED": "true",
    "OTEL_SEMCONV_STABILITY_OPT_IN": "http",
}
#: What a process says of its own memory, processor time, threads, open files and garbage collections.
_OF_THE_PROCESS = {"process.memory.usage", "process.cpu.time", "process.thread.count", "process.open_file_descriptor.count", "cpython.gc.collections"}
#: What the SDK counts of the spans and records that left it, and of those it lost.
_OF_THE_TELEMETRY = {
    "otel.sdk.processor.span.processed",
    "otel.sdk.processor.log.processed",
    "otel.sdk.exporter.span.exported",
    "otel.sdk.exporter.log.exported",
}


def test_a_stopped_server_has_exported_each_request_it_served_and_no_probe(tmp_path: Path) -> None:
    """uvicorn ends its process by the SIGTERM it took, so the SDK's own flush at exit never runs.

    The thing read is named `livez`, which only an expression that holds the whole path tells from the probe. A request on
    the serving port is a line of the access log, and one on the probes' own port is none. The process measures itself, and
    never the host it runs on.
    """
    launcher, probes_port = [str(Path(sys.executable).with_name("opentelemetry-instrument"))], _free_port()
    with otlp_receiver() as gateway:
        env = {**_EXPORTING, "OTEL_EXPORTER_OTLP_ENDPOINT": gateway.url, "DEPENDENCY": gateway.url, "PROBES_PORT": str(probes_port)}
        with _uvicorn(tmp_path, "uvloop", launcher=launcher, extra_env=env) as server:
            for path in ("/things/livez", "/livez", "/readyz"):
                httpx.get(server.url(path), timeout=10)
            for path in ("/livez", "/readyz"):
                httpx.get(f"http://127.0.0.1:{probes_port}{path}", timeout=10)
            server.proc.send_signal(signal.SIGTERM)
            exited = server.exited_within(_EXIT_WITHIN_S)

        records = [(logger, record.body.string_value) for logger, record in gateway.records]

        assert exited, server.lines
        # `GET` is the call the route made.
        assert {span.name for span in gateway.spans} == {"GET /ping", "GET /things/{name}", "GET"}
        (served,) = [span for span in gateway.spans if span.name == "GET /things/{name}"]
        measured = {metric.name for metric in gateway.metrics}
        assert "http.server.request.duration" in measured
        assert {name for name in measured if name.startswith(("process.", "system.", "cpython."))} == _OF_THE_PROCESS
        assert measured >= _OF_THE_TELEMETRY
        assert [text for logger, text in records if logger == "lakehouse.armed"] == ["thing_read", "torn_down"]
        assert [record.trace_id for _, record in gateway.records if record.body.string_value == "thing_read"] == [served.trace_id]
        assert [record for record in records if record[0] == "httpx"] == []
        assert [record.body.string_value for _, record in gateway.records if record.severity_number >= SeverityNumber.SEVERITY_NUMBER_ERROR] == []
        assert not server.printed("ERROR"), server.lines
        accessed = [path for line in server.lines for path in re.findall(r'"GET (\S+) HTTP/1.1"', line)]
        assert [path for path in accessed if path != "/ping"] == ["/things/livez", "/livez", "/readyz"]


_NO_SERVER = textwrap.dedent(
    """
    import asyncio
    import signal

    from fastapi import FastAPI

    from lakehouse.process.draining import arm_drain_on_sigterm


    async def main():
        arm_drain_on_sigterm(FastAPI())
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(3)
        print("SURVIVED_SIGTERM", flush=True)


    asyncio.run(main())
    """
)


def test_with_no_handler_to_hand_on_to_sigterm_keeps_its_default_action() -> None:
    """Nothing installed a Python handler, so SIGTERM's disposition was the default: terminate. Arming
    the drain must not turn that into "ignore"."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("RASK_", "OTEL_"))}
    done = subprocess.run([sys.executable, "-c", _NO_SERVER], capture_output=True, text=True, env=env, timeout=30, check=False)

    assert "SURVIVED_SIGTERM" not in done.stdout, f"an armed process with the default disposition outlived SIGTERM: {done.stdout}{done.stderr}"
    assert done.returncode == -signal.SIGTERM, f"expected death by SIGTERM, got {done.returncode}: {done.stderr}"
