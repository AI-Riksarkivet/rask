"""The catalog served live: its app under a real uvicorn on a real `dir` namespace, its bus, and its timer's ticks.

For a test whose claim needs the catalog's own lifespan and a socket a stock client can reach, as a reader of its doors
or a writer through pylance on a namespace client does.
"""

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, override

import pytest

from lakehouse.events.bus import BusUnavailableError
from tests.bus_double import BusDouble, session_holding
from tests.live_server import loop_of, serve


if TYPE_CHECKING:
    from catalog.api.ticks import Tick


class CatalogBus(BusDouble):
    """The catalog's connection to the bus: while ``away`` every publish is refused, as by a bus that does not answer."""

    def __init__(self) -> None:
        super().__init__()
        self.away = False

    @override
    async def send(self, topic: str, body: bytes, *, message_id: str, timeout: float) -> None:
        if self.away:
            raise BusUnavailableError("this process is not connected to the bus")
        await super().send(topic, body, message_id=message_id, timeout=timeout)


def catalog_bus(monkeypatch: pytest.MonkeyPatch) -> CatalogBus:
    """Name the catalog of this test one :class:`CatalogBus`, on which it announces every write: call before
    :func:`live_catalog`, whose lifespan then holds it in place of a connection."""
    import catalog.main

    bus = CatalogBus()
    for name, value in {"LANCE_LINEAGE_EMIT_ENABLED": "true", "RASK_BUS_URL": "nats://bus.test:4222", "RASK_BUS_USER": "catalog"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(catalog.main, "bus_session", session_holding(bus))
    return bus


@contextmanager
def live_catalog(root: Path, monkeypatch: pytest.MonkeyPatch, **env: str) -> Generator[str]:
    """The catalog app under a live uvicorn on a real `dir` namespace at ``root``; yields its base URL."""
    for key, value in {
        "LANCE_REST_IMPL": "dir",
        "LANCE_REST_ROOT": str(root),
        "LANCE_S3_ACCESS_KEY_ID": "test",
        "LANCE_S3_SECRET_ACCESS_KEY": "test",
        "RASK_OIDC_ENABLED": "false",
        "RASK_FGA_ENABLED": "false",
        **env,
    }.items():
        monkeypatch.setenv(key, value)
    from catalog.core.config import get_settings

    get_settings.cache_clear()
    from catalog.main import app

    try:
        with serve(app) as url:
            yield url
    finally:
        get_settings.cache_clear()


def catalog_tick[R](catalog_url: str, tick: Callable[[Tick], Awaitable[R]], *, timeout: float = 120, clock: Callable[[], datetime] | None = None) -> R:
    """One ``tick`` of the catalog :func:`live_catalog` serves at ``catalog_url``, run on that server's own event loop with
    the catalog's settings, as the catalog's timer runs it; answers what the tick reports. ``clock`` is the wall clock
    the tick judges a deadline by, the real one unless given."""
    from catalog.api.ticks import Tick
    from catalog.core.config import get_settings
    from catalog.main import app

    async def run() -> R:
        return await tick(Tick(app, get_settings(), clock=clock) if clock is not None else Tick(app, get_settings()))

    return asyncio.run_coroutine_threadsafe(run(), loop_of(catalog_url)).result(timeout=timeout)
