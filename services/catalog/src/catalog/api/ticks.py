"""What one tick of a catalog timer works with.

A tick has no caller, but it uses the same helpers a request does, so it carries a `Request` of its own whose caches
live for that tick.
"""

from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import FastAPI, Request

from catalog.api.dependencies import ObjectUuids, Resolver, control_emitter_of
from catalog.core.config import Settings
from catalog.services.owed_control import CatalogControl
from lakehouse.storage.options import StorageOptions


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Tick:
    """One tick's collaborators.

    Args:
        app: The catalog app, its lifespan started.
        settings: The catalog's settings.
        clock: The wall clock a due time is judged by.
        control: The control emitter the tick announces on; the app's own unless given.
    """

    def __init__(self, app: FastAPI, settings: Settings, *, clock: Callable[[], datetime] = _utc_now, control: CatalogControl | None = None) -> None:
        self.app = app
        self.settings = settings
        self.clock = clock
        self.request = Request({"type": "http", "app": app, "method": "POST", "path": "/", "headers": [], "query_string": b"", "path_params": {}, "state": {}})
        self.control = (
            control if control is not None else control_emitter_of(self.request, ObjectUuids(self.request, settings, resolver=Resolver(self.request, settings)))
        )

    @property
    def storage_options(self) -> StorageOptions:
        """The store options a tick opens a table with."""
        return self.settings.storage_options(plane="data")
