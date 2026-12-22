"""A process's connection to the bus with no broker behind it: it keeps each publish, and hands a followed message to
the service's own handling.

It says nothing of what a broker does: permissions, ended sessions and stored duplicates need the nats-auth lane.
Messages are numbered from 1 across all topics, and `read` reads them back by that sequence.
"""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Final, override

from pydantic import BaseModel, ConfigDict

from lakehouse.events.bus import MAX_PAYLOAD_BYTES, Bus, BusSettings, BusUnavailableError, Follow, Reach, StreamPage
from lakehouse.events.bus_delivery import Delivery
from lakehouse.process.own_threads import ThreadSet
from lakehouse.process.supervision import Supervisor


#: How long a followed message waits for the service's lifespan to have started the follow it is for.
_STARTED_WITHIN_SECONDS: Final = 5.0

#: A body nested as deep as the payload cap allows, so as deep as any delivery can be. `json.loads` raises
#: `RecursionError` on it on CPython 3.15; a parser that read it whole would leave it to the reader's own depth bound.
DEEPEST_BODY: Final = b"[" * (MAX_PAYLOAD_BYTES // 2) + b"]" * (MAX_PAYLOAD_BYTES // 2)


class Sent(BaseModel):
    """One message the bus took: on which topic, under which message id, and the envelope it carried."""

    model_config = ConfigDict(frozen=True)

    topic: str
    message_id: str
    envelope: dict[str, Any]

    @property
    def event(self) -> Any:
        """The event the envelope carries, as its producer signed it."""
        return self.envelope["data"]


class BusDouble(Bus):
    """A connected `Bus` that keeps every publish in `sent`.

    Attributes:
        failing: Raised for each publish, when set.
        failing_on: The one topic `failing` applies to; every topic when None.
        down: The connection is away: `connected` is False and `read` raises. A publish is still taken.
    """

    def __init__(self, *, failing: Exception | None = None) -> None:
        super().__init__(BusSettings.model_construct(url="nats://bus.test:4222", user="test"), ThreadSet("bus-double"))
        self.sent: list[Sent] = []
        self.failing = failing
        self.failing_on: str | None = None
        self.down = False
        # Marked as having held a connection, so a readiness probe judges it at once.
        self._held.set()
        self._follows: dict[str, Follow] = {}
        self._handed_count = 0
        self._expired_through = 0

    @property
    def events(self) -> list[Any]:
        """The events published, in order, each as its producer signed it."""
        return [sent.event for sent in self.sent]

    @override
    async def send(self, topic: str, body: bytes, *, message_id: str, timeout: float) -> None:
        if self.failing is not None and self.failing_on in (None, topic):
            raise self.failing
        self.sent.append(Sent(topic=topic, message_id=message_id, envelope=json.loads(body)))

    def take(self, topic: str, envelope: Mapping[str, Any]) -> None:
        """Append `envelope` to the stream as another process's publish on `topic`."""
        self.sent.append(Sent(topic=topic, message_id=f"sent-{len(self.sent) + 1}", envelope=dict(envelope)))

    def expire_through(self, sequence: int) -> None:
        """Drop every message up to `sequence` from the stream, as its retention would."""
        self._expired_through = max(self._expired_through, sequence)

    @override
    async def read(self, stream: str, subject: str, *, after: int, limit: int, oldest: bool = False) -> StreamPage:
        """The messages kept on `subject` after sequence `after`, paged by `StreamPage`'s own rules.

        The page's end is the subject's last message, or the stream's last sequence when it holds none on the subject.

        Raises:
            BusUnavailableError: The connection is `down`.
        """
        if self.down:
            raise BusUnavailableError(f"this process is not connected to the bus: {subject} was not read")
        held = [(n, sent) for n, sent in enumerate(self.sent, start=1) if sent.topic == subject and n > self._expired_through]
        reach = Reach(end=held[-1][0]) if held else Reach(end=len(self.sent), emptied_to=self._expired_through + 1)
        place = StreamPage.first_place(after, reach.end, limit, oldest=oldest)
        page = [] if place is None else [(n, sent) for n, sent in held if n > place][:limit]
        messages = [Delivery(subject=subject, body=json.dumps(sent.envelope).encode(), sequence=n, attempt=1) for n, sent in page]
        return StreamPage.of(after, reach, messages)

    @property
    @override
    def connected(self) -> bool:
        """Up unless the test set `down`."""
        return not self.down

    @override
    async def follow(self, stream: str, subject: str, handle: Follow) -> None:
        """Hold the service's handling of `subject` for `broadcast`, until cancelled."""
        self._follows[subject] = handle
        await asyncio.Event().wait()

    async def broadcast(self, subject: str, envelope: Mapping[str, Any] | bytes) -> None:
        """Hand `envelope` to the service's handling of `subject`.

        What the handling raises is raised here; the real loop logs it and goes on to the next message.

        Raises:
            TimeoutError: The service follows no such subject.
        """
        handle = self._follows[await self._started(self._follows, subject)]
        await handle(self._delivery(envelope, subject=subject))

    def _delivery(self, envelope: Mapping[str, Any] | bytes, *, subject: str) -> Delivery:
        self._handed_count += 1
        body = envelope if isinstance(envelope, bytes) else json.dumps(envelope).encode()
        return Delivery(subject=subject, body=body, sequence=self._handed_count, attempt=1)

    @staticmethod
    async def _started(held: Mapping[str, object], name: str) -> str:
        """`name`, once the service's lifespan has started the loop that holds it."""
        async with asyncio.timeout(_STARTED_WITHIN_SECONDS):
            while name not in held:
                await asyncio.sleep(0.01)
        return name


def session_holding(bus: BusDouble) -> Callable[..., AbstractAsyncContextManager[Bus | None]]:
    """A stand-in for `bus_session` that holds `bus`: `monkeypatch.setattr(<service main>, "bus_session", session_holding(bus))`."""

    @asynccontextmanager
    async def session(_loops: Supervisor, _settings: BusSettings | None = None) -> AsyncGenerator[Bus | None]:
        yield bus

    return session
