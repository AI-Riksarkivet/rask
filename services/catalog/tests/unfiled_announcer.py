"""An announcer for a test that calls a catalog door straight, with no database to file in: it files nothing and sends
each announcement as the door sends it. What the filing does is pinned through the app, on the catalog's own database,
by `services/catalog/tests/test_a_door_that_stopped_after_its_change_is_announced_by_the_relay.py`."""

from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import cast

from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.announcing import Announcer, Filing, GrantAction, TupleKey, grant_announcement
from catalog.services.announcement_intents import Announcement, ControlMessage, Evidence, LineageMarker
from catalog.services.events_owed import OwedEvent
from lakehouse.events.control_emit import ControlEmitter
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids, fga_writes


class _UnfiledFiling:
    """A :class:`Filing` that holds no row: a control event is emitted when the door sends it, and one owed in a door's
    transaction is emitted when the door sends it after that transaction committed; a lineage marker goes nowhere."""

    def __init__(self, control: ControlEmitter) -> None:
        self._control = control
        self._owed: dict[str, CatalogControlEvent] = {}

    def of(self, announcement: Announcement) -> Announcement:
        return announcement

    @asynccontextmanager
    async def changing(self) -> AsyncGenerator[None]:
        """Around the door's change: with no row filed, a refusal has nothing to withdraw."""
        yield

    async def send(self, announcement: Announcement) -> None:
        if isinstance(announcement.message, ControlMessage):
            await self._control.emit(announcement.message.event)

    async def owe(self, session: AsyncSession, announcement: Announcement) -> OwedEvent | None:
        del session
        message = announcement.message
        if not isinstance(message, ControlMessage):
            raise TypeError(f"only a control announcement is owed in its change's transaction, not a {type(message).__name__}")
        self._owed[message.event.event_id] = message.event
        return OwedEvent(event_id=message.event.event_id, topic="control", body=message.event.model_dump_json())

    async def sent(self, *owed: OwedEvent | None) -> None:
        for sent in owed:
            if sent is not None and (event := self._owed.pop(sent.event_id, None)) is not None:
                await self._control.emit(event)

    async def send_grant_changes(
        self, filed: Mapping[TupleKey, Announcement], changed: Iterable[fga_writes.ClientTuple], *, action: GrantAction, actor: str | None, reason: str
    ) -> None:
        for t in changed:
            if fga_ids.names_someone(t.user):
                await self.send(filed.get((t.object, t.relation, t.user)) or grant_announcement(t, action=action, actor=actor, extra={"reason": reason}))


class _Unfiled:
    def __init__(self, control: ControlEmitter) -> None:
        self._control = control

    def marker(
        self,
        segments: list[str],
        *,
        author: str | None,
        operation: str,
        uuids: DatasetUuids,
        source_uri: str | None = None,
        renamed_from: list[str] | None = None,
    ) -> LineageMarker:
        return LineageMarker(
            segments=segments,
            author=author,
            operation=operation,
            uuids=uuids,
            source_uri=source_uri,
            renamed_from=renamed_from,
            event_time=datetime.now(UTC).isoformat(),
        )

    @asynccontextmanager
    async def announcing(self, *, door: str, target: str, announcements: Sequence[Announcement]) -> AsyncGenerator[Filing]:
        del door, target, announcements
        yield cast(Filing, _UnfiledFiling(self._control))

    async def landed(self, evidence: Evidence) -> bool:
        """Judged only on a keyed takeover, which no straight call of a door makes."""
        raise AssertionError(f"a door called straight judged {evidence!r}")


def unfiled(control: ControlEmitter) -> Announcer:
    """An announcer that sends each control event to ``control`` and each lineage marker nowhere, filing nothing."""
    return cast(Announcer, _Unfiled(control))
