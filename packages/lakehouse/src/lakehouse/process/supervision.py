"""The background loops a process supervises, and the process's own end when one of them ends.

A loop that ended while its process serves would leave a pod that is Ready and does nothing. So start every loop under a
`Supervisor`, which ends the process when one ends, and Kubernetes starts the container again (ADR 0203).
"""

import asyncio
import logging
import os
import threading
from collections.abc import Callable, Coroutine
from time import monotonic
from typing import Any, Final, NoReturn, Self

from opentelemetry import metrics, trace
from opentelemetry._logs import get_logger_provider
from starlette.concurrency import run_in_threadpool

from lakehouse.process.own_threads import ThreadSet


log = logging.getLogger(__name__)

#: The exit code of a process that ended itself because something in it stopped working.
EX_SOFTWARE: Final = 70
#: The longest the end of a process waits for its logs, metrics and traces to leave it, all three together.
FLUSH_SECONDS: Final = 3.0
#: The BaseExceptions that ask the process or a task to stop.
_STOPS: Final = (KeyboardInterrupt, SystemExit, GeneratorExit, asyncio.CancelledError)

type Work = Callable[[], Coroutine[Any, Any, None]]
#: How a process ends itself: `end_process`, or a recorder in a test. Its signature is open because each end passes the
#: fields of its log line as keywords.
type EndProcess = Callable[..., NoReturn]


def is_panic(exc: BaseException) -> bool:
    """Whether `exc` is a native library's panic: a BaseException that is neither an Exception nor a request to stop.

    pyo3 raises a Rust panic as a BaseException whose class no module exports, so it is told by what it is not. A group is a
    panic when it holds no request to stop.
    """
    if isinstance(exc, Exception):
        return False
    if isinstance(exc, BaseExceptionGroup):
        return exc.subgroup(_STOPS) is None
    return not isinstance(exc, _STOPS)


def is_fault(exc: BaseException) -> bool:
    """Whether `exc` is a fault a boundary may absorb: an Exception or a native library's panic, never a request to stop."""
    return isinstance(exc, Exception) or is_panic(exc)


def flush_telemetry(seconds: float) -> None:
    """Flush the stream log handlers, then give OpenTelemetry's logs, traces and metrics `seconds` at most.

    The second flush runs on a thread that is left behind when the time is up, because the SDK's batch processors
    (opentelemetry-sdk 1.45.2) ignore the timeout they are given.
    """
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.flush()
    if seconds <= 0:
        return
    flushing = threading.Thread(target=_flush_providers, args=(monotonic() + seconds,), name="telemetry-flush", daemon=True)
    flushing.start()
    flushing.join(seconds)


def _flush_providers(deadline: float) -> None:
    for provider in (get_logger_provider(), trace.get_tracer_provider(), metrics.get_meter_provider()):
        force_flush = getattr(provider, "force_flush", None)
        left = deadline - monotonic()
        if force_flush is None or left <= 0:
            continue
        try:
            force_flush(timeout_millis=int(left * 1000))
        except Exception:  # noqa: BLE001, S112 — a failed flush cannot stop a process from ending, and has nowhere to be logged
            continue


def end_process(event: str, *, code: int = EX_SOFTWARE, cause: BaseException | None = None, flush_seconds: float = FLUSH_SECONDS, **extra: object) -> NoReturn:
    """Log `event`, flush the telemetry for `flush_seconds` at most, and end this process with `code`.

    The platform keeps a pod's records from their OTLP copy alone, so without the flush this last line would be lost. It ends
    by `os._exit` because `sys.exit` waits for every thread, and one that never returns would keep the pod up.
    """
    log.critical(event, extra=extra, exc_info=cause)
    flush_telemetry(flush_seconds)
    os._exit(code)


class Supervisor:
    """The named background work of one process; a piece that ends unasked ends the process.

    A loop (`keep`) runs until the process stops, so any end of it before then is a failure, a return included. A task
    (`start`) runs until its work is done, and only its failure ends the process. A piece that is cancelled was stopped, and
    ends nothing.

    `threads` is this supervisor's own thread set, for the blocking calls of its loops. It is closed when the supervisor is
    left, once every piece has ended.
    """

    def __init__(self, *, end: EndProcess = end_process) -> None:
        self._end = end
        self._running: dict[asyncio.Task[None], tuple[str, bool]] = {}
        self._winding_down = False
        self.threads = ThreadSet("own")

    def keep(self, name: str, loop: Work) -> asyncio.Task[None]:
        """Run `loop` as the background loop `name` until the process stops; the task that runs it."""
        return self._spawn(name, loop, kept=True)

    def start(self, name: str, work: Work) -> asyncio.Task[None]:
        """Run `work` as the background task `name` until it is done; the task that runs it."""
        return self._spawn(name, work, kept=False)

    def wind_down(self) -> None:
        """Let every piece end from now on without ending the process."""
        self._winding_down = True

    @property
    def running(self) -> list[asyncio.Task[None]]:
        """The work still running, oldest first."""
        return list(self._running)

    async def stop(self) -> None:
        """Wind down, cancel what still runs, and wait for each piece to end."""
        self.wind_down()
        running = list(self._running)
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        try:
            await self.stop()
        finally:
            await run_in_threadpool(self.threads.close)  # it blocks until each started call has ended

    def _spawn(self, name: str, work: Work, *, kept: bool) -> asyncio.Task[None]:
        task = asyncio.create_task(work(), name=name)
        self._running[task] = (name, kept)
        task.add_done_callback(self._ended)
        return task

    def _ended(self, task: asyncio.Task[None]) -> None:
        name, kept = self._running.pop(task)
        if self._winding_down or task.cancelled():
            return
        cause = task.exception()
        if cause is None and not kept:
            return
        self._end("background_work_ended", loop=name, cause=cause)


__all__ = ["EX_SOFTWARE", "FLUSH_SECONDS", "EndProcess", "Supervisor", "Work", "end_process", "flush_telemetry", "is_fault", "is_panic"]
