"""Stands in for the catalog's control emitter, for a test of what a door announces.

It keeps the events and neither signs, stores nor publishes them. Set it with
`app.dependency_overrides[get_control_emitter]`.
"""

from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.events_owed import OwedEvent
from lakehouse.events.control_events import CatalogControlEvent


class ControlEmitterDouble:
    """A `catalog.services.owed_control.CatalogControl` whose `events` lists what was emitted or sent, in order.

    An event that a door owes or seals is listed once the door sends it, so one whose change rolled back never is.
    """

    def __init__(self) -> None:
        self.events: list[CatalogControlEvent] = []
        self._owed: dict[str, CatalogControlEvent] = {}

    async def emit(self, event: CatalogControlEvent) -> None:
        self.events.append(event)

    def signed(self, event: CatalogControlEvent) -> dict[str, Any]:
        """The event as its row holds it, without a signature."""
        return event.model_dump(mode="json")

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        """The event unchanged: no uuid is looked up."""
        return event

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        """Holds the event until it is sent, and writes nothing in `session`."""
        del session
        self._owed[event.event_id] = event
        return OwedEvent(event_id=event.event_id, topic="control", body=event.model_dump_json())

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        """Holds the event until it is sent. Its body is the bare event, without the envelope the real one has."""
        self._owed[event.event_id] = event
        return OwedEvent(event_id=event.event_id, topic="control", body=event.model_dump_json())

    async def send(self, *owed: OwedEvent | None) -> None:
        for sent in owed:
            if sent is not None and (event := self._owed.pop(sent.event_id, None)) is not None:
                self.events.append(event)
