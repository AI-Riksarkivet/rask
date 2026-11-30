"""The catalog's control emitter: every control event it announces is a row it owes the bus (ADR 0230 §7, ADR 0231).

A door whose change is a row of the catalog's database writes the event in that change's transaction (:meth:`owe`) and,
once the transaction commits, publishes it (:meth:`send`): the change and its event commit together or not at all, so an
event that cannot be written (the catalog's key unresolved past the signing gate, or an event its model refuses) fails the
transaction and with it the change. Every other door announces with :meth:`emit`, which writes the row in a transaction
of its own right after the change and then publishes it, so a process that dies between the change and that write loses
the event, and one that dies after it leaves the row for the relay (`catalog.api.events_relay`).

Each row is SIGNED WHEN IT IS WRITTEN, with the catalog's own key, for the person the event names ([[XC-078]]): the body
is the signed envelope as the bus carries it, the request's trace among its attributes (ADR 0209). One event id is one
row: a write under an id a row already holds keeps that row, and what is published is always the row's own body
(:func:`publish_owed`), whichever door or relay sends it.

The door's own publish is one bounded attempt and never an error of the request: the change committed, and a publish the
bus did not take leaves the row owed for the relay. A publish that failed counts under ``staged="true"`` where its row is
owed, and under ``staged="false"`` where no row could be written either, which is an event lost; an event :meth:`emit`
cannot sign is withheld and counted under ``reason="unsigned"``.
"""

import json
import logging
from typing import Any, Final, Protocol, runtime_checkable

from lance_namespace import ServiceUnavailableError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import events_owed
from catalog.services.events_owed import OwedEvent
from lakehouse.database import Database
from lakehouse.events.bus import Bus, publish_event  # noqa: TID251 — the publish of an owed event is a registered publish site
from lakehouse.events.cloud_events import CloudEvent, control_envelope
from lakehouse.events.control_emit import ControlSign
from lakehouse.events.control_events import CONTROL_TOPIC, CatalogControlEvent, ControlAction, ControlObjectType
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed.signing_key import SigningKeyUnavailableError


__all__ = [
    "CatalogControl",
    "ControlEventUnsignedError",
    "NoControl",
    "OwedControlEmitter",
    "OwedPublisher",
    "bounded",
    "make_catalog_control",
    "owe_control",
    "owed_body",
    "publish_owed",
]

log = logging.getLogger(__name__)

#: The most of a writer's own words (an event id, an action, an error) one log line carries.
_MAX_LOGGED_CHARS: Final = 300


def bounded(text: str) -> str:
    """``text`` cut to what one log line carries of a writer's own words."""
    return text if len(text) <= _MAX_LOGGED_CHARS else f"{text[:_MAX_LOGGED_CHARS]}..."


class ControlEventUnsignedError(ServiceUnavailableError):
    """A change's control event could not be signed, so it was not written, and the transaction of the change rolls back:
    the catalog's signing key is unresolved, the outage the signing gate answers (503, code 17) until the key is read
    again (`catalog/api/signing_gate.py`)."""


@runtime_checkable
class CatalogControl(Protocol):
    """Where the catalog's doors announce a control event: as a row of its own transaction (:meth:`emit`), or as a row of
    the transaction of the change it announces (:meth:`owe`, then :meth:`send` once that transaction committed)."""

    async def emit(self, event: CatalogControlEvent) -> None:
        """Owe ``event`` in a transaction of its own and publish what its row holds; never raises."""
        ...

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        """``event`` with the uuids it names its object by, read before a door's transaction opens."""
        ...

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        """Write ``event`` owed in ``session``'s transaction; the row still owed under its id, ``None`` where a row of the
        id is already sent or refused, or emission is off.

        Raises:
            ControlEventUnsignedError: The event cannot be signed: the catalog's key is unresolved.
        """
        ...

    async def send(self, *owed: OwedEvent | None) -> None:
        """Publish what each row ``owed`` holds once its transaction committed, and mark it sent; never raises."""
        ...

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        """``event`` signed and enveloped as a row keeps it, written nowhere; ``None`` where emission is off. What a door
        files before its change (`catalog.api.announcing`).

        Raises:
            ControlEventUnsignedError: The event cannot be signed: the catalog's key is unresolved.
        """
        ...


class NoControl:
    """The off state (control emission disabled, or no bus to publish on): nothing is owed or published."""

    async def emit(self, event: CatalogControlEvent) -> None:
        del event

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        return event

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        del session, event
        return None

    async def send(self, *owed: OwedEvent | None) -> None:
        del owed

    def seal(self, event: CatalogControlEvent) -> OwedEvent | None:
        del event


def owed_body(envelope: CloudEvent) -> str:
    """``envelope`` as a row of events owed keeps it: the JSON the bus carries, with the trace it was written under."""
    return json.dumps(envelope.as_wire())


def _topic_of(owed: OwedEvent, lineage_topic: str) -> str:
    return CONTROL_TOPIC if owed.topic == "control" else lineage_topic


async def publish_owed(bus: Bus, owed: OwedEvent, *, lineage_topic: str, timeout_seconds: float) -> None:
    """Publish the envelope the row ``owed`` holds, as it was written: its attributes, its ``data`` and the trace it was
    written under, which the publish continues (`lakehouse.events.bus.publish_event`), under its ``event_id``. The one way
    a door and the relay publish an owed event.

    Raises:
        pydantic.ValidationError: The row holds no envelope.
        ValueError: The envelope is past the bus's size; nothing was sent.
        TimeoutError: The bus did not acknowledge in time.
        BusUnavailableError: No connection is up, or the bus refused the publish (`MessageIdTakenError` where it holds
            another message under the id).
    """
    await publish_event(bus, CloudEvent.model_validate_json(owed.body), topic=_topic_of(owed, lineage_topic), timeout_seconds=timeout_seconds)


class OwedControlEmitter:
    """The catalog's control emitter over its database and its connection to the bus, signing with ``sign``.

    Args:
        bus: This process's connection to the bus.
        database: The catalog's database, where each event is owed.
        timeout_seconds: How long one publish may take.
        sign: The catalog's control signer, or ``None`` for a catalog with no signing identity, which owes and publishes
            its events unsigned.
        lineage_topic: The lineage lane's topic, where a row of that lane is published.
    """

    def __init__(self, bus: Bus, database: Database, *, timeout_seconds: float, sign: ControlSign | None, lineage_topic: str) -> None:
        self._bus = bus
        self._database = database
        self._timeout_seconds = timeout_seconds
        self._sign = sign
        self._lineage_topic = lineage_topic
        # What this description SAYS is load-bearing: an operator reads it to decide whether a rising count lost anything.
        self._undelivered = Undelivered(
            "catalog",
            "control",
            description=(
                "catalog control events that did not reach the bus when they were announced, by `reason`: `publish` (the bus "
                "refused or timed out) or `unsigned` (the catalog's signing key is unresolved, or it cannot sign the event at "
                "all), and by `staged`: whether a row of events owed holds the event for the relay to deliver. The change "
                "ITSELF happened and is audited. An event no row holds is LOST, and an `unsigned` one is never written."
            ),
        )

    async def emit(self, event: CatalogControlEvent) -> None:
        try:
            owed = self._signed(event)
        except Exception as exc:  # noqa: BLE001 — after the change: an event it cannot sign is withheld, never raised
            self._undelivered.withheld("unsigned")
            log.warning("control_emit_withheld_unsigned", extra={"action": event.action, "event_id": event.event_id, "error": bounded(str(exc))}, exc_info=exc)
            return
        try:
            async with self._database.writing() as session:
                held = await events_owed.owe(session, [owed])
        except Exception as exc:  # noqa: BLE001 — after the change: whatever kept the row from being written is never the request's
            # No row holds it, so the publish below is the only delivery it gets: counted as lost when that fails too. A
            # request past its deadline commits nothing more (its commit mark is closed), and its change still stands.
            log.warning("control_event_not_owed", extra={"action": event.action, "event_id": event.event_id, "error": bounded(f"{type(exc).__name__}: {exc}")})
            await self._publish(owed, owing=False)
            return
        await self.send(*held)

    async def named(self, event: CatalogControlEvent) -> CatalogControlEvent:
        return event

    async def owe(self, session: AsyncSession, event: CatalogControlEvent) -> OwedEvent | None:
        held = await events_owed.owe(session, [self.seal(event)])
        return held[0] if held else None

    def seal(self, event: CatalogControlEvent) -> OwedEvent:
        try:
            return self._signed(event)
        except SigningKeyUnavailableError as exc:
            raise ControlEventUnsignedError(f"the catalog cannot sign the {event.action} this change announces, so nothing was changed; retry") from exc

    async def send(self, *owed: OwedEvent | None) -> None:
        await _mark_sent(self._database, [event.event_id for event in owed if event is not None and await self._publish(event, owing=True)])

    def _signed(self, event: CatalogControlEvent) -> OwedEvent:
        """``event`` signed and enveloped as a row keeps it.

        Raises:
            SigningKeyUnavailableError: The catalog's key is unresolved.
            Exception: Whatever else the signer raises for an event it cannot sign.
        """
        wire: dict[str, Any] = event.model_dump(mode="json")
        if self._sign is not None:
            wire = self._sign(wire)
        envelope = control_envelope(wire).under_current_trace()
        return OwedEvent(event_id=envelope.id, topic="control", body=owed_body(envelope))

    async def _publish(self, owed: OwedEvent, *, owing: bool) -> bool:
        """Publish the row ``owed`` once; whether the bus took it. A failure is counted, by whether a row holds the event."""
        if (exc := await _published_once(self._bus, owed, lineage_topic=self._lineage_topic, timeout_seconds=self._timeout_seconds)) is not None:
            self._undelivered.unpublished(staged=owing)
            log.warning(
                "control_publish_failed",
                extra={"event_id": bounded(owed.event_id), "staged": owing, "error": bounded(f"{type(exc).__name__}: {exc}")},
                exc_info=exc,
            )
            return False
        return True


async def _published_once(bus: Bus, owed: OwedEvent, *, lineage_topic: str, timeout_seconds: float) -> Exception | None:
    """Publish the row ``owed`` once after its change; what kept the bus from taking it, or ``None`` where it took it."""
    try:
        await publish_owed(bus, owed, lineage_topic=lineage_topic, timeout_seconds=timeout_seconds)
    except Exception as exc:  # noqa: BLE001 — after the change: the bus's failure is never the request's, and the row stays owed
        return exc
    return None


async def _mark_sent(database: Database, published: list[str]) -> None:
    """Mark the rows ``published`` sent; never raises."""
    if not published:
        return
    try:
        async with database.writing() as session:
            await events_owed.mark_sent(session, published)
    except Exception as exc:  # noqa: BLE001 — after the publish: an unmarked row is the relay's to send again, never the request's failure
        # Published and still owed: the relay sends it again under its id, which the stream stores once in its window.
        log.warning("event_owed_sent_unmarked", extra={"event_ids": published[:20], "error": bounded(f"{type(exc).__name__}: {exc}")})


class OwedPublisher:
    """A door's publish of the rows of the lineage lane it marked owed, once their transaction committed: each published
    as its row holds it (:func:`publish_owed`) and marked sent, and one the bus did not take left owed for the relay.

    Args:
        bus: This process's connection to the bus.
        database: The catalog's database, where each event is owed.
        timeout_seconds: How long one publish may take.
        lineage_topic: The lineage lane's topic.
    """

    def __init__(self, bus: Bus, database: Database, *, timeout_seconds: float, lineage_topic: str) -> None:
        self._bus = bus
        self._database = database
        self._timeout_seconds = timeout_seconds
        self._lineage_topic = lineage_topic

    async def send(self, *owed: OwedEvent | None) -> None:
        """Publish what each row ``owed`` holds and mark it sent; never raises."""
        await _mark_sent(self._database, [event.event_id for event in owed if event is not None and await self._published(event)])

    async def _published(self, owed: OwedEvent) -> bool:
        if (exc := await _published_once(self._bus, owed, lineage_topic=self._lineage_topic, timeout_seconds=self._timeout_seconds)) is not None:
            log.warning("event_owed_publish_failed", extra={"event_id": bounded(owed.event_id), "error": bounded(f"{type(exc).__name__}: {exc}")})
            return False
        return True


def make_catalog_control(
    *, enabled: bool, bus: Bus | None, database: Database, timeout_seconds: float, sign: ControlSign | None, lineage_topic: str
) -> CatalogControl:
    """The catalog's control emitter: owing each event and publishing it where emission is on and the process holds a
    connection to the bus, the off state otherwise. Built once in the lifespan onto ``app.state.control_emitter``."""
    if enabled and bus is not None:
        return OwedControlEmitter(bus, database, timeout_seconds=timeout_seconds, sign=sign, lineage_topic=lineage_topic)
    return NoControl()


async def owe_control(  # noqa: PLR0913 — the event's fields, as `emit_control` takes them
    control: CatalogControl,
    session: AsyncSession,
    *,
    action: ControlAction,
    object_type: ControlObjectType,
    object_id: str,
    actor: str | None,
    extra: dict[str, Any] | None = None,
    object_name: str | None = None,
) -> OwedEvent | None:
    """Build a control event as `lakehouse.events.control_emit.emit_control` does and owe it in ``session``'s transaction.
    An event naming a table or a namespace by name is built by its door and named (:meth:`CatalogControl.named`) before
    the transaction opens, since naming reads the store.

    Raises:
        pydantic.ValidationError: The event's model refuses it, a fault of the door that builds it: the transaction, and
            the change with it, rolls back.
        ControlEventUnsignedError: The event cannot be signed.
    """
    event = CatalogControlEvent(action=action, object_type=object_type, object_id=object_id, object_name=object_name, actor=actor, extra=extra or {})
    return await control.owe(session, event)
