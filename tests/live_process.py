"""The catalog as a process of its own, for a claim about its memory or about two processes of it beside each other."""

import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path

from tests.loopback import free_ports


#: Far above a catalog's boot under a loaded suite, so that only a hang reaches it.
_START_SECONDS = 150


@contextmanager
def catalog_process(log: Path, env: Mapping[str, str], *, cpus: set[int] | None = None) -> Generator[tuple[str, int]]:
    """Run the catalog on `env` alone, writing its output to `log`; yields its `host:port` and its process id once it listens.

    The parser and header limit are the ones the chart starts it with (`rask.headerLimitArgs`). With `cpus` given it is
    held to them before it imports Lance, so that every thread Lance starts is held to them too.
    """
    (port,) = free_ports(1)
    command = [sys.executable, "-m", "uvicorn", "catalog.main:app", "--port", str(port), "--http=h11", "--h11-max-incomplete-event-size=65536"]
    with log.open("w") as out:
        process = subprocess.Popen(command, env=dict(env), stdout=out, stderr=out)
        try:
            if cpus is not None:
                os.sched_setaffinity(process.pid, cpus)
            deadline = time.monotonic() + _START_SECONDS
            while True:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError(f"the catalog did not start: {log.read_text()[-2000:]}") from None
                    time.sleep(0.2)
            yield f"127.0.0.1:{port}", process.pid
        finally:
            process.terminate()
            process.wait(timeout=60)
