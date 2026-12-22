"""An app under a real uvicorn, for a claim about the wire: `TestClient` calls the app in-process, with no HTTP parser."""

import asyncio
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager

import uvicorn
from fastapi import FastAPI


#: The event loop each served app runs on, by its base URL.
_LOOPS: dict[str, asyncio.AbstractEventLoop] = {}

#: Far above a catalog's boot under a loaded suite, so that only a hang reaches it.
_START_SECONDS = 150


@contextmanager
def serve(app: FastAPI) -> Generator[str]:
    """Serve `app` on a thread with its lifespan run; yields its base URL once it accepts connections.

    The parser and header limit are the ones the chart starts a service with (`rask.headerLimitArgs`).
    """
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on", http="h11", h11_max_incomplete_event_size=65536)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + _START_SECONDS
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    _LOOPS[url] = server.servers[0].get_loop()
    try:
        yield url
    finally:
        del _LOOPS[url]
        server.should_exit = True
        thread.join(timeout=30)


def loop_of(url: str) -> asyncio.AbstractEventLoop:
    """The event loop of the app `serve` serves at `url`."""
    return _LOOPS[url]
