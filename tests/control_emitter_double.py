"""A service's control emitter, for a test whose claim is what a door announces on the control lane: each event the door
emits, or owes or seals and then sends, is kept, in order, where the real emitter would sign it, write its row and publish it on
the bus.

A test hands it to the app in place of the emitter its lifespan builds (`app.dependency_overrides[get_control_emitter]`).
What signing, the rows of events owed and the bus do with an event is driven through `tests.bus_double` and the seam's
own tests.
"""

from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services.events_owed import OwedEvent
from lakehouse.events.control_events import CatalogControlEvent


class ControlEmitterDouble:
    """The `catalog.services.owed_control.CatalogControl` a test reads back: :attr:`events`, in the order they were emitted
    or sent. An event owed in a door's transaction is kept once the door sends it, which it does only after that
    transaction committed, so an event of a change that rolled back is never kept."""

    def __init__(self) -> None:
        self.events: list[CatalogControlEvent] = []
        self._owed: dict[str, CatalogControlEvent] = {}

    async def emit(self, event: CatalogControlEvent) -> None:
        """Keep ``event``."""
        self.events.append(event)

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        """``event`` as it is."""
        return event

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        """Hold ``event`` for its send; nothing is written in ``session``."""
        del session
        self._owed[event.event_id] = event
        return OwedEvent(event_id=event.event_id, topic="control", body=event.model_dump_json())

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        """Hold ``event`` for its send, as a door files it before its change; its body is the event, no envelope."""
        self._owed[event.event_id] = event
        return OwedEvent(event_id=event.event_id, topic="control", body=event.model_dump_json())

    async def send(self, *owed: OwedEvent | None) -> None:
        """Keep each event ``owed`` names, in the order sent."""
        for sent in owed:
            if sent is not None and (event := self._owed.pop(sent.event_id, None)) is not None:
                self.events.append(event)
