"""The worker does not start with a store credential that nobody chose, such as a default naming the store's root key.

The check is made at the start, so that tests and tools can build the settings without a credential.
"""

import asyncio

import pytest
from tests.secret_store_double import SecretStoreDouble

from maintenance import worker
from maintenance.core.config import MaintenanceSettings


async def _start(settings: MaintenanceSettings) -> bool:
    """Starts the worker with a time limit, since a start that passed the credential check would wait for the bus."""
    return await asyncio.wait_for(worker.run(settings, asyncio.Event()), timeout=20)


@pytest.mark.asyncio
async def test_boot_refuses_a_missing_key_the_way_it_refuses_a_missing_secret() -> None:
    settings = MaintenanceSettings(MAINTENANCE_S3_BUCKET="b", s3_secret_access_key="scoped-secret")

    with pytest.raises(ValueError, match="MAINTENANCE_S3_ACCESS_KEY_ID is required"):
        await _start(settings)


@pytest.mark.asyncio
async def test_boot_refuses_a_whole_static_pair_nobody_acknowledged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key pair in the environment never rotates, so a service signs with one only where an operator has said so."""
    monkeypatch.delenv("RASK_INSECURE_ALLOW_STATIC_STORE_KEY", raising=False)
    settings = MaintenanceSettings(MAINTENANCE_S3_BUCKET="b", s3_access_key_id="rask-maintenance", s3_secret_access_key="scoped-secret")

    with pytest.raises(ValueError, match="RASK_INSECURE_ALLOW_STATIC_STORE_KEY"):
        await _start(settings)


@pytest.mark.asyncio
async def test_boot_refuses_an_acknowledged_pair_where_the_chart_named_a_secret_store(secret_store: SecretStoreDouble) -> None:
    """A service with a secret store is a deployment, which signs with its ServiceAccount token alone. The acknowledgement
    is for test runs."""
    settings = MaintenanceSettings(MAINTENANCE_S3_BUCKET="b", s3_access_key_id="rask-maintenance", s3_secret_access_key="scoped-secret")

    with pytest.raises(ValueError, match="signs with its ServiceAccount token alone: set MAINTENANCE_S3_WEB_IDENTITY_TOKEN_FILE"):
        await _start(settings)

    assert secret_store.login.call_count == 1
