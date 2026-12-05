"""The catalog's control emitter: every control event it announces is a row it owes the bus (ADR 0230 §7, ADR 0231).

A door whose change is a row of the catalog's database writes the event in that change's transaction (:meth:`owe`) and,
once the transaction commits, publishes it (:meth:`send`): the change and its event commit together or not at all, so an
event that cannot be written (the catalog's key unresolved past the signing gate, or an event its model refuses) fails the
transaction and with it the change. Every other door announces with :meth:`emit`, which writes the row in a transaction
of its own right after the change and then publishes it, so a process that dies between the change and that write loses
the event, and one that dies after it leaves the row for the relay (`catalog.api.events_relay`).

Each row is SIGNED WHEN IT IS WRITTEN, with the catalog's own key, for the person the event names ([[XC-078]]): the body
is the signed envelope as the bus carries it, the request's trace among its attributes (ADR 0209). One event id is one
row: a write under an id a row already holds keeps that row, and what is published is always the row's own body, through
the process's one publisher (`catalog.services.owed_publisher.OwedPublisher`), which the lineage lane's rows go through
too (`catalog.services.owed_lineage.BusEmitter`).

The door's own publish is one bounded attempt and never an error of the request: the change committed, and a publish the
bus did not take leaves the row owed for the relay. A publish that failed counts under ``staged="true"`` where its row is
owed, and under ``staged="false"`` where no row could be written either, which is an event lost; an event whose row could
not be written counts under ``reason="no_row"`` however its publish went, and an event :meth:`emit` cannot sign is
withheld and counted under ``reason="unsigned"``.
"""

import logging
from typing import Any, Protocol, runtime_checkable

from lance_namespace import ServiceUnavailableError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.services import events_owed
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_publisher import Delivery, OwedPublisher, bounded, said
from lakehouse.events.cloud_events import control_envelope
from lakehouse.events.control_emit import ControlSign
from lakehouse.events.control_events import CatalogControlEvent, ControlAction, ControlObjectType
from lakehouse.events.owed_rows import owed_body
from lakehouse.events.undelivered import Undelivered
from lakehouse.governed.signing_key import SigningKeyUnavailableError


__all__ = [
    "CatalogControl",
    "ControlEventUnsignedError",
    "NoControl",
    "OwedControlEmitter",
    "make_catalog_control",
    "owe_control",
]

log = logging.getLogger(__name__)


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


class OwedControlEmitter:
    """The catalog's control emitter over the process's publisher of owed rows, signing with ``sign``.

    Args:
        publisher: The process's one publisher of the rows the catalog owes, on its connection to the bus and its database.
        sign: The catalog's control signer, or ``None`` for a catalog with no signing identity, which owes and publishes
            its events unsigned.
    """

    def __init__(self, publisher: OwedPublisher, *, sign: ControlSign | None) -> None:
        self._publisher = publisher
        self._sign = sign
        # What this description SAYS is load-bearing: an operator reads it to decide whether a rising count lost anything.
        self._undelivered = Undelivered(
            "catalog",
            "control",
            description=(
                "catalog control events that did not reach the bus when they were announced, by `reason`: `publish` (the bus "
                "refused or timed out), `unsigned` (the catalog's signing key is unresolved, or it cannot sign the event at "
                "all) or `no_row` (the row that holds the event for the relay could not be written, counted however its "
                "publish went), and by `staged`: whether a row of events owed holds the event for the relay to deliver. The "
                "change ITSELF happened and is audited. An event no row holds is LOST if its publish failed, and an "
                "`unsigned` one is never written."
            ),
            publishes=True,
        )

    async def emit(self, event: CatalogControlEvent) -> None:
        try:
            owed = self._signed(event)
        except Exception as exc:  # noqa: BLE001 — after the change: an event it cannot sign is withheld, never raised
            self._undelivered.withheld("unsigned")
            log.warning("control_emit_withheld_unsigned", extra={"action": event.action, "event_id": event.event_id, "error": bounded(str(exc))}, exc_info=exc)
            return
        self._count(owed, await self._publisher.owe(owed))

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
        published: list[str] = []
        for event in owed:
            if event is None:
                continue
            if (failure := await self._publisher.publish(event)) is None:
                published.append(event.event_id)
            else:
                self._count(event, Delivery(owing=True, failure=failure))
        await self._publisher.mark_sent(published)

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

    def _count(self, owed: OwedEvent, delivery: Delivery) -> None:
        """Count and log what kept ``owed`` from the bus or from a row when it was announced."""
        if delivery.no_row:
            self._undelivered.unowed()
        if delivery.failure is not None:
            self._undelivered.unpublished(staged=delivery.owing)
            log.warning(
                "control_publish_failed",
                extra={"event_id": bounded(owed.event_id), "staged": delivery.owing, "error": said(delivery.failure)},
                exc_info=delivery.failure,
            )


def make_catalog_control(*, enabled: bool, publisher: OwedPublisher | None, sign: ControlSign | None) -> CatalogControl:
    """The catalog's control emitter: owing each event and publishing it through ``publisher`` where emission is on and
    the process holds a connection to the bus, the off state otherwise. Built once in the lifespan onto
    ``app.state.control_emitter``."""
    if enabled and publisher is not None:
        return OwedControlEmitter(publisher, sign=sign)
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
