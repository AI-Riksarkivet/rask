"""A process's probes, served from a thread and a port of their own.

On the serving port a probe waits behind a burst of requests, past the kubelet's timeout, and a replica that serves
correctly is restarted. A probe served from another loop says nothing of the serving loop by itself, so that loop marks a
beat, and `/livez` fails once the last one is `STALE_SECONDS` old.
"""

import asyncio
import threading
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from time import monotonic
from typing import Any, Final

import uvicorn
from fastapi import FastAPI
from opentelemetry import metrics
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState

from lakehouse.process.correlation import FRAMEWORK_TELEMETRY_OFF
from lakehouse.process.probes import ReadyCheck, make_probes_router


#: How long the probes' server is given to start, and then to stop.
START_SECONDS: Final = 10.0
#: How often a loop marks a beat.
BEAT_SECONDS: Final = 1.0
#: How old the last beat may be before `/livez` fails.
STALE_SECONDS: Final = 30.0
_POLL_SECONDS: Final = 0.05
#: Histogram bounds in seconds, from a loop that turns freely to one held for a third of `STALE_SECONDS`.
_DELAY_BOUNDS: Final = (0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 5, 10)


def _delay_histogram(meter: metrics.Meter) -> metrics.Histogram:
    return meter.create_histogram(
        "eventloop.delay",
        unit="s",
        description="How late the process's event loop came back from a one-second sleep: a blocking call on the loop, or too little processor time.",
        explicit_bucket_boundaries_advisory=list(_DELAY_BOUNDS),
    )


_DELAY = _delay_histogram(metrics.get_meter("lance.app"))


class LoopBeat:
    """Whether an event loop still turns: the loop runs `run`, and any thread may ask `alive`."""

    def __init__(self) -> None:
        self._at = monotonic()

    def mark(self) -> None:
        """Mark a beat now."""
        self._at = monotonic()

    async def run(self) -> None:
        """Mark a beat every `BEAT_SECONDS` until cancelled, and record how late each came."""
        while True:
            self.mark()
            slept = monotonic()
            await asyncio.sleep(BEAT_SECONDS)
            # uvloop 0.23.0 keeps whole milliseconds and may wake just early; the SDK warns on a negative value and drops it.
            _DELAY.record(max(0.0, monotonic() - slept - BEAT_SECONDS))

    def alive(self) -> bool:
        """Whether the last beat is younger than `STALE_SECONDS`."""
        return monotonic() - self._at < STALE_SECONDS


class _ProbeProtocol(H11Protocol):
    """HTTP for probes alone: no request is a line of the access log.

    `h11` refuses a header past 16 KiB while it still arrives; the default parser keeps one of any length in memory.
    """

    def __init__(self, config: uvicorn.Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        # uvicorn 0.54.0's `access_log=False` empties the process's one access logger, the serving port's too.
        self.access_log = False


class ProbeServer:
    """One uvicorn server for `app` on `port`, run on a daemon thread with a loop of its own.

    The app's lifespan is not run.
    """

    def __init__(self, app: FastAPI, port: int, *, name: str) -> None:
        self._port = port
        self._server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_config=None, lifespan="off", http=_ProbeProtocol))
        self._thread = threading.Thread(target=self._server.run, name=name, daemon=True)

    def start(self) -> None:
        """Start the server's thread; `started` says when it serves."""
        self._thread.start()

    def started(self) -> bool:
        """Whether the server accepts connections.

        Raises:
            RuntimeError: The server's thread ended before it served, as when the port is taken.
        """
        if self._server.started:
            return True
        if not self._thread.is_alive():
            raise RuntimeError(f"the probes did not start on port {self._port}")
        return False

    def ask_to_stop(self) -> None:
        """Ask the server to stop; `stopped` says when its thread has ended."""
        self._server.should_exit = True

    def stopped(self) -> bool:
        """Whether the server's thread has ended."""
        return not self._thread.is_alive()

    def stop(self) -> None:
        """Ask the server to stop and wait at most `START_SECONDS` for its thread."""
        self.ask_to_stop()
        self._thread.join(timeout=START_SECONDS)


@contextmanager
def serving(app: FastAPI, port: int, *, name: str) -> Generator[None]:
    """Serve `app` on `port` from a thread until the block ends, for a process that runs no loop yet.

    Raises:
        RuntimeError: The server did not start within `START_SECONDS`.
    """
    server = ProbeServer(app, port, name=name)
    server.start()
    deadline = monotonic() + START_SECONDS
    try:
        while not server.started():
            if monotonic() >= deadline:
                raise RuntimeError(f"the probes did not start on port {port}")
            threading.Event().wait(_POLL_SECONDS)
        yield
    finally:
        server.stop()


@asynccontextmanager
async def serving_beside(app: FastAPI, ready_check: ReadyCheck, port: int) -> AsyncGenerator[None]:
    """Serve `app`'s probes on `port` from a thread until the block ends, with `/livez` following the calling loop.

    Raises:
        RuntimeError: The server did not start within `START_SECONDS`.
    """
    beat = LoopBeat()
    probes = FastAPI(title=f"{app.title} probes", docs_url=None, redoc_url=None, openapi_url=None, telemetry=FRAMEWORK_TELEMETRY_OFF)
    probes.state = app.state
    probes.include_router(make_probes_router(ready_check, beat.alive))
    server = ProbeServer(probes, port, name="probes")
    beating = asyncio.create_task(beat.run(), name="probes-beat")
    server.start()
    deadline = monotonic() + START_SECONDS
    try:
        while not server.started():
            if monotonic() >= deadline:
                raise RuntimeError(f"the probes did not start on port {port}")
            await asyncio.sleep(_POLL_SECONDS)
        yield
    finally:
        beating.cancel()
        await asyncio.gather(beating, return_exceptions=True)
        # Polled, so the wait holds no thread of any pool.
        server.ask_to_stop()
        deadline = monotonic() + START_SECONDS
        while not server.stopped():
            if monotonic() >= deadline:
                break
            await asyncio.sleep(_POLL_SECONDS)


__all__ = ["BEAT_SECONDS", "STALE_SECONDS", "START_SECONDS", "LoopBeat", "ProbeServer", "serving", "serving_beside"]
