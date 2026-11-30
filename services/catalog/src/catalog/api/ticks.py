"""What one tick of a catalog timer works with (`catalog.api.timers` runs each on its period).

A tick is the catalog acting on its own, with no caller: it converges records the control root holds (a due erasure
release, a hold past its deadline, a staged event, a version whose announcement the catalog holds no record of, a namespace index's history, the
declaration git renders). Its work reaches the catalog's state the way a door's does, through the helpers a request
resolves its namespaces, uuids and emitters with, so a :class:`Tick` carries a request scope of its own: the app, and a
cache that lives for this tick alone, as a request's does for the request.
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
    """One tick's collaborators: the app's state, the settings, the clock a deadline is judged by, the control lane.

    Args:
        app: The catalog app whose lifespan built what the tick works with.
        settings: The catalog's settings.
        clock: The wall clock a due time is judged by.
        control: The control emitter the tick announces on; the app's own, naming each object by its uuids, unless given.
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
        """The store options a tick opens a table with, under the data plane's bounds as a door's are."""
        return self.settings.storage_options(plane="data")
