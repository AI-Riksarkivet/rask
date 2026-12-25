"""A worker renews its session with the bus before it ends, and its connection is away until the bus has answered the new sign-in.

A readiness probe that falls in that moment waits for the connection, or each renewal could report the bus as down.
"""

import asyncio
from pathlib import Path
from typing import NoReturn
from unittest.mock import AsyncMock, create_autospec

import pytest
from nats.aio.client import Client
from tests.loopback_bus import loopback_bus, tls_of

from lakehouse.database import Database
from lakehouse.events.bus import BusSettings
from lakehouse.events.control_emit import NoopControlEmitter
from lakehouse.process.supervision import Supervisor
from maintenance.core.config import MaintenanceSettings
from maintenance.core.lineage_emit import NoopEmitter
from maintenance.services import tasks
from maintenance.services.queue import QueueUnavailableError, TaskQueue


#: The bus of a worker whose client is a double, so nothing dials it.
_BUS = {"RASK_BUS_URL": "nats://bus:4222", "RASK_BUS_USER": "maintenance-worker"}


@pytest.mark.parametrize(
    ("back_after", "answers"),
    [
        pytest.param(0.1, True, id="the-connection-comes-back"),
        pytest.param(None, False, id="the-connection-stays-away"),
    ],
)
@pytest.mark.asyncio
async def test_a_readiness_read_waits_for_a_connection_that_is_reconnecting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, back_after: float | None, answers: bool
) -> None:
    """The read meets the client after it has sent its token and before the bus has answered it."""
    monkeypatch.setattr("maintenance.services.queue._RECONNECTED_WITHIN_SECONDS", 0.5)
    tls, ca = tls_of(tmp_path, "bus-ca")
    token, ca_file = tmp_path / "token", tmp_path / "ca.crt"
    token.write_text("the-pods-token")
    ca_file.write_bytes(ca)
    async with loopback_bus(tls) as bus, Supervisor() as loops:
        settings = BusSettings.model_validate(
            {"RASK_BUS_URL": bus.url, "RASK_BUS_USER": "maintenance-worker", "RASK_BUS_TOKEN_FILE": str(token), "RASK_BUS_CA_FILE": str(ca_file)}
        )
        queue = await TaskQueue.connect(settings, loops=loops)
        try:
            bus.answering.clear()
            bus.cut()
            async with asyncio.timeout(10):
                while bus.signed_in < 2:
                    await asyncio.sleep(0.01)
            if back_after is not None:
                asyncio.get_running_loop().call_later(back_after, bus.answering.set)

            told = None
            try:
                await queue.answering()
            except QueueUnavailableError as exc:
                told = str(exc)
        finally:
            bus.answering.set()
            await queue.close()

    assert told == (None if answers else "the connection to the bus is not up")


class _Ended(Exception):  # noqa: N818 — what stands in for the process's end, not an error
    pass


@pytest.mark.asyncio
async def test_a_renewal_that_fails_ends_the_process_as_a_kept_loop_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bus ends a session that nobody renews, whatever is running, so a worker whose renewal failed must be restarted."""
    monkeypatch.setattr("lakehouse.events.bus._RENEW_MARGIN_SECONDS", (300.0, 300.0))
    client = create_autospec(Client, instance=True)
    client.force_reconnect = AsyncMock(side_effect=RuntimeError("the socket is gone"))
    monkeypatch.setattr("maintenance.services.queue.nats.connect", AsyncMock(return_value=client))
    ended: list[tuple[str, object, str]] = []

    def end(event: str, **extra: object) -> NoReturn:
        ended.append((event, extra.get("loop"), str(extra.get("cause"))))
        raise _Ended(event)

    async with Supervisor(end=end) as loops:
        queue = await TaskQueue.connect(BusSettings.model_validate(_BUS), loops=loops)
        async with asyncio.timeout(5):
            while not ended and not client.force_reconnect.await_count:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0)  # the turn in which a task that has ended tells its supervisor
        await queue.close()

    assert ended == [("background_work_ended", "maintenance-bus-session", "the socket is gone")]


@pytest.mark.asyncio
async def test_a_renewal_that_fails_while_the_worker_drains_ends_nothing(monkeypatch: pytest.MonkeyPatch, maintenance_database: Database) -> None:
    """The pulls here return nothing until the renewal has failed. The drain waits for them, so the failure falls inside
    it."""
    monkeypatch.setattr("lakehouse.events.bus._RENEW_MARGIN_SECONDS", (float("inf"), float("inf")))
    draining, failed = asyncio.Event(), asyncio.Event()

    async def _gone_once_the_worker_drains() -> None:
        await draining.wait()
        failed.set()
        raise RuntimeError("the socket is gone")

    async def _nothing_pulled(_queue: TaskQueue, _stream: str, _consumer: str, *, wait: float, answered_within: float) -> None:
        await failed.wait()

    async def _unanswered(_queue: TaskQueue, *_asked: str) -> NoReturn:
        raise QueueUnavailableError("the bus answers nothing")

    client = create_autospec(Client, instance=True)
    client.force_reconnect = AsyncMock(side_effect=_gone_once_the_worker_drains)
    monkeypatch.setattr("maintenance.services.queue.nats.connect", AsyncMock(return_value=client))
    monkeypatch.setattr(TaskQueue, "bind_claims", AsyncMock())
    monkeypatch.setattr(TaskQueue, "schedule_every", AsyncMock())
    monkeypatch.setattr(TaskQueue, "pulled", _nothing_pulled)
    monkeypatch.setattr(TaskQueue, "stream_state", _unanswered)
    monkeypatch.setattr(TaskQueue, "consumer_state", _unanswered)
    settings = MaintenanceSettings.model_validate({"s3_bucket": "b", "bus": _BUS})
    ended: list[tuple[str, object]] = []

    def end(event: str, **extra: object) -> NoReturn:
        ended.append((event, extra.get("loop")))
        raise _Ended(event)

    async with (
        asyncio.timeout(10),
        tasks.running_worker(
            settings, ready=lambda: True, emitter=NoopEmitter(), control=NoopControlEmitter(), secrets=None, database=maintenance_database, end=end
        ),
    ):
        draining.set()

    assert (failed.is_set(), ended) == (True, [])
