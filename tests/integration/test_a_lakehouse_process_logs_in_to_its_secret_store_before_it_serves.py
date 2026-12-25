"""A process its secret store will not admit stops at the login, naming its role, before it serves or takes a task."""

import asyncio
from collections.abc import Callable, Coroutine

import pytest
from fastapi import FastAPI

from catalog.core.config import Settings
from lakehouse.governed import secrets
from maintenance import worker
from maintenance.core.config import MaintenanceSettings
from tests.secret_store_double import SecretStoreDouble


async def _catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    # The module builds its app from the settings at import, and a fixture sets them after collection.
    from catalog import main as catalog_main

    monkeypatch.setattr(catalog_main, "get_settings", lambda: Settings.model_validate({}))
    await catalog_main.lifespan(FastAPI()).__aenter__()


async def _worker(_monkeypatch: pytest.MonkeyPatch) -> None:
    bus = {"RASK_BUS_URL": "nats://bus:4222", "RASK_BUS_USER": "maintenance-worker"}
    await worker.run(MaintenanceSettings.model_validate({"s3_bucket": "b", "bus": bus}), asyncio.Event())


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(_catalog, id="catalog"),
        pytest.param(_worker, id="maintenance-worker"),
    ],
)
def test_a_process_the_store_never_admits_ends_its_start_on_the_login_naming_its_role(
    monkeypatch: pytest.MonkeyPatch, secret_store: SecretStoreDouble, start: Callable[[pytest.MonkeyPatch], Coroutine[None, None, None]]
) -> None:
    # The start retries the login for a while, here with no wait between tries.
    monkeypatch.setattr(secrets, "_LONGEST_BACKOFF_SECONDS", 0)
    secret_store.login.mock(return_value=secret_store.refused(400, "role not found"))

    with pytest.raises(RuntimeError, match=f"gave this process no usable login as its role '{secret_store.ROLE}'"):
        asyncio.run(asyncio.wait_for(start(monkeypatch), timeout=60))

    monkeypatch.delenv("RASK_SECRET_STORE_ADDR")
    assert (secret_store.login.call_count > 1, secrets.secret_store_configured()) == (True, False)
