"""The worker signs in to the bus with its pod's own token, and holds no other credential for it."""

import asyncio
import json
import logging
from pathlib import Path

import pytest
from tests.loopback_bus import loopback_bus

from lakehouse.process.supervision import Supervisor
from maintenance.core.config import MaintenanceSettings
from maintenance.services.tasks import connected_queue


@pytest.mark.asyncio
async def test_the_worker_signs_in_as_its_own_user_with_its_pods_token_on_a_bus_that_offers_no_tls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The environment is the one the chart gives the pod for a `nats://` bus. nats-py 2.17.0 refuses such a bus for a client
    that was handed anything to verify a certificate with."""
    (token := tmp_path / "bus-token").write_text("the-workers-pods-token\n")
    async with loopback_bus(None) as bus, Supervisor() as loops:
        monkeypatch.setenv("RASK_BUS_URL", f"nats://127.0.0.1:{bus.port}")
        monkeypatch.setenv("RASK_BUS_USER", "maintenance-worker")
        monkeypatch.setenv("RASK_BUS_TOKEN_FILE", str(token))
        monkeypatch.setenv("RASK_BUS_SESSION_SECONDS", "300")
        settings = MaintenanceSettings()

        async def connect() -> None:
            async with connected_queue(settings, loops) as queue:
                assert queue is not None

        def refusals() -> list[tuple[str, str]]:
            return [(record.getMessage(), getattr(record, "error", "")) for record in caplog.records if record.levelno >= logging.WARNING]

        connecting = asyncio.create_task(connect())
        try:
            # A client that is refused dials again for ever, so the first refusal ends the wait too.
            async with asyncio.timeout(10):
                while not connecting.done() and not refusals():
                    await asyncio.sleep(0.01)
            assert refusals() == []
            await connecting
        finally:
            connecting.cancel()

    signed_in, _ = json.JSONDecoder().raw_decode(bus.received.decode().partition("CONNECT ")[2])
    assert (signed_in["auth_token"], signed_in["name"]) == ("the-workers-pods-token", "maintenance-worker")
