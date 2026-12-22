"""The maintenance worker process: runs the tasks of the work queue, one at a time per replica.

It serves no API, only `/livez` and `/readyz` for the kubelet. They run on a thread of their own, since uvicorn on the
main thread would take SIGTERM and stop answering while the last task still runs. `/livez` therefore follows a beat that
the worker's own event loop marks, and fails when that loop stops turning.

Run it with `python -m maintenance.worker`.
"""

import asyncio
import logging
import os
import signal
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager, suppress

from fastapi import FastAPI

from lakehouse.governed.signing_key import attach_signing, signing_ready_check
from lakehouse.process import probe_server
from lakehouse.process.lifecycle import mark_draining, mark_started
from lakehouse.process.supervision import FLUSH_SECONDS, Supervisor, flush_telemetry
from lakehouse.service_app.factory import build_service_app
from maintenance.core.config import MaintenanceSettings, get_settings
from maintenance.runtime import collaborators, reported_health, reported_readiness, standing
from maintenance.services.tasks import running_worker


log = logging.getLogger(__name__)

#: How long a start may take before the process ends, to be started again. Keep it under the kubelet's startup allowance
#: (300 s).
START_SECONDS = 240.0
EXIT_UNSTARTED = 70


@asynccontextmanager
async def _serves_no_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    """The probes' app starts nothing: the process around it does."""
    yield


_beat = probe_server.LoopBeat()


_PROBE_MAX_BODY_BYTES = 64 * 1024
_PROBE_DEADLINE_SECONDS = 30.0
app = build_service_app(
    title="Lance table maintenance worker",
    docs_enabled=False,
    audit_enabled=get_settings().audit_enabled,
    lifespan=_serves_no_lifespan,
    log=log,
    ready_check=signing_ready_check(reported_readiness),
    live_check=_beat.alive,
    max_body_bytes=_PROBE_MAX_BODY_BYTES,
    request_deadline_seconds=_PROBE_DEADLINE_SECONDS,
)


@contextmanager
def serving_probes(port: int) -> Generator[None]:
    """Serve the probes on `port` from a thread until the block ends.

    Raises:
        RuntimeError: The server did not start, as when the port is taken.
    """
    _beat.mark()
    with probe_server.serving(app, port, name="maintenance-worker-probes"):
        yield


async def _work(settings: MaintenanceSettings, stop: asyncio.Event, started: asyncio.Event) -> None:
    """Start the worker, run it until `stop`, then let its running task finish. In read-only mode, only wait."""
    if settings.read_only:
        await _held(stop, started)
        return
    async with (
        # Entered first, so its threads outlive everything below that runs blocking calls on them.
        Supervisor() as loops,
        standing(app, settings, loops) as stands,
        collaborators(app, settings, loops, secrets=stands.secrets, database=stands.database) as held,
        running_worker(
            settings,
            ready=lambda: held.ready() and not stop.is_set(),
            emitter=held.lineage,
            control=held.control,
            secrets=stands.secrets,
            database=stands.database,
        ) as queue,
    ):
        if queue is None:
            raise RuntimeError("MAINTENANCE_NATS_URL names no bus: the worker has no queue to take a task from")
        app.state.health = reported_health(settings, queue, secrets=stands.secrets, database_settings=stands.database_settings, threads=loops.threads)
        app.state.health.watch(loops)
        mark_started(app)
        started.set()
        log.info("maintenance_worker_started")
        await stop.wait()
        mark_draining(app)
        log.info("maintenance_worker_stopping", extra={"drain_seconds": settings.drain_seconds})
        # Before the drain, since a loop that ends unasked ends the process and would cut the running pass short. The
        # pass keeps the session and the key it holds.
        await loops.stop()


async def _held(stop: asyncio.Event, started: asyncio.Event) -> None:
    """Wait for `stop` in read-only mode (`MAINTENANCE_READ_ONLY`), with no bus and no store opened.

    Every task stays on the queue with its deliveries unspent. One that ages out there (after a day) is queued again by the
    first audit after the mode ends.
    """
    # Readiness holds back a process that has not said whether it signs.
    attach_signing(app, None)
    mark_started(app)
    started.set()
    log.info("maintenance_worker_held_for_read_only_window")
    await stop.wait()
    mark_draining(app)


async def run(settings: MaintenanceSettings, stop: asyncio.Event) -> bool:
    """Run the worker until `stop` is set, let its running task finish, and close what it opened.

    A worker asked to stop while it is still starting is cancelled there.

    Returns:
        Whether the worker had started when it was asked to stop.

    Raises:
        RuntimeError: No bus is configured.
        TimeoutError: The worker did not start within `START_SECONDS`.
    """
    started = asyncio.Event()
    beat = asyncio.create_task(_beat.run(), name="maintenance-worker-beat")
    work = asyncio.create_task(_work(settings, stop, started), name="maintenance-worker")
    asked = asyncio.create_task(stop.wait(), name="maintenance-worker-stop")
    begun = asyncio.create_task(started.wait(), name="maintenance-worker-started")
    try:
        await asyncio.wait({work, asked, begun}, timeout=START_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if not started.is_set() and not work.done():
            work.cancel()
            with suppress(asyncio.CancelledError):
                await work
            if not stop.is_set():
                raise TimeoutError(f"the worker did not start within {START_SECONDS:.0f} s")
            log.info("maintenance_worker_stopped", extra={"started": False})
            return False
        await work
        log.info("maintenance_worker_stopped", extra={"started": True})
        return True
    finally:
        for task in (asked, begun, beat):
            task.cancel()
        await asyncio.gather(asked, begun, beat, return_exceptions=True)


async def _until_signalled(settings: MaintenanceSettings) -> bool:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return await run(settings, stop)


def _end_unstarted(code: int) -> None:
    """End a process whose start was abandoned, without waiting for its threads.

    A blocking start step, such as a secret read retried while the secret store is down, cannot be cancelled, and a normal
    exit would wait for it. The logs are flushed first, for at most `FLUSH_SECONDS`.
    """
    flush_telemetry(FLUSH_SECONDS)
    os._exit(code)


def main() -> None:
    """Serve the probes and run the worker until SIGTERM or SIGINT."""
    settings = get_settings()
    with serving_probes(settings.worker_port):
        try:
            started = asyncio.run(_until_signalled(settings))
        except TimeoutError:
            log.exception("maintenance_worker_start_outrun")
            _end_unstarted(EXIT_UNSTARTED)
        else:
            if not started:
                _end_unstarted(0)


if __name__ == "__main__":
    main()
