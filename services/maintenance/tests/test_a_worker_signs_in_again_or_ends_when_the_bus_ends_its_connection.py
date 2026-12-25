"""A worker keeps one client on the bus for as long as it runs. A pass must not lose its process to a connection the client can
open again, and a process whose client has closed for good must not go on without one.
"""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from tests.loopback_bus import LoopbackBus, loopback_bus, tls_of

from lakehouse.events.bus import BusSettings
from lakehouse.process.supervision import EndProcess, Supervisor
from maintenance.services.queue import TaskQueue


async def _comes_true(holds: Callable[[], bool], *, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while not holds():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def _presenting(directory: Path, bus: LoopbackBus, ca: bytes) -> BusSettings:
    (directory / "token").write_text("the-pods-token")
    (directory / "ca.crt").write_bytes(ca)
    return BusSettings.model_validate(
        {
            "RASK_BUS_URL": bus.url,
            "RASK_BUS_USER": "maintenance-worker",
            "RASK_BUS_TOKEN_FILE": str(directory / "token"),
            "RASK_BUS_CA_FILE": str(directory / "ca.crt"),
        }
    )


@pytest.mark.asyncio
async def test_a_worker_whose_bus_presents_a_new_ca_takes_it_from_the_bundle_its_pod_holds_then(tmp_path: Path) -> None:
    """It trusts the CA before too until its process ends."""
    tls, ca = tls_of(tmp_path, "first-ca")
    async with loopback_bus(tls) as bus, Supervisor() as loops:
        queue = await TaskQueue.connect(bus.url, _presenting(tmp_path, bus, ca), name="maintenance-worker", loops=loops)
        try:
            bus.tls, replaced = tls_of(tmp_path, "second-ca")
            (tmp_path / "ca.crt").write_bytes(replaced)
            bus.cut()

            signed_in = await _comes_true(lambda: bus.signed_in == 2)
        finally:
            await queue.close()

    assert signed_in, f"the worker dialled {bus.taken - 1} times and never took the certificate of the CA its pod now holds"


@pytest.mark.asyncio
async def test_a_worker_whose_session_the_bus_revokes_ends_its_process(tmp_path: Path) -> None:
    """nats-py 2.17.0 closes the client for good on this, unlike on a session that ran out."""
    tls, ca = tls_of(tmp_path, "bus-ca")
    ended: list[str] = []

    def end(event: str, **_extra: object) -> None:
        ended.append(event)

    async with loopback_bus(tls) as bus, Supervisor() as loops:
        queue = await TaskQueue.connect(bus.url, _presenting(tmp_path, bus, ca), name="maintenance-worker", loops=loops, end=cast("EndProcess", end))
        try:
            bus.refuse("User Authentication Revoked")

            await _comes_true(lambda: bool(ended))
        finally:
            await queue.close()

    assert ended == ["maintenance_bus_closed"]
