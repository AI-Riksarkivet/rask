"""An override of the catalog's settings reaches the namespace a route is handed.

FastAPI keys ``app.dependency_overrides`` on the dependency callable, so a dependency that called ``get_settings()``
in its body would read the process's settings whatever a test overrode. ``get_namespace`` takes ``request_settings``
as a dependency of its own, and this drives that through FastAPI's own resolution.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from catalog.api import dependencies as deps
from catalog.core.config import Settings
from tests.catalog_settings import catalog_settings


def test_an_override_of_the_settings_is_what_the_namespace_is_opened_with() -> None:
    app = FastAPI()

    @app.get("/probe/{id}")
    async def probe(ns: deps.NamespaceDep) -> dict[str, bool]:  # noqa: ARG001
        return {"ok": True}

    overridden = catalog_settings(LANCE_REST_IMPL="dir")
    opened_with: list[Settings] = []

    class _Connections:
        def connection(self, settings: Settings, **_: object) -> object:
            opened_with.append(settings)
            return object()

    app.dependency_overrides[deps.request_settings] = lambda: overridden
    app.state.connections = _Connections()

    response = TestClient(app).get("/probe/lance_catalog$thing")

    assert (response.status_code, [settings is overridden for settings in opened_with]) == (200, [True])
