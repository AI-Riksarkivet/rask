"""Best-effort control-plane change-events from a service that does not relay, written as rows the catalog relays.

The write half of :mod:`lakehouse.events.control_events`, which owns the wire model, for maintenance (the expired-trash
purge destroys bytes and revokes grants). It publishes nothing: it signs each event as itself and writes the envelope as
an ``owed`` row of ``rask.events_owed`` (:func:`lakehouse.events.owed_rows.owe_event`), and the catalog's relay
verifies the signature against the role the action names and publishes it (ADR 0230 §7, §9). The catalog owes and
publishes its own control events itself (`catalog.services.owed_control`), and shares from here the event's builder
(:func:`emit_control`), the signer's type and the off state's protocol.

**One implementation.** Maintenance may not import the catalog, and ``lakehouse`` is importable by every service by
construction, so the write half lives here once.

**Written after the change, best-effort.** The purge awaits it AFTER its bytes are deleted and its grants revoked, so a
change that did not happen is never announced, and every error is swallowed and counted: raising there would fail a
reclamation that irreversibly happened.

**Signed at emit** ([[XC-078]]). A row proves nothing about who wrote it, so the actor an event names is a claim until
its signature proves which service stamped it. The emitter signs each event with its service's own key through the
injected ``sign`` before it writes the row. An event it cannot sign, its key unresolved or the event without a canonical
form, is WITHHELD and counted, while the signer reports itself not ready. A service run with no signing identity (a stack
with no secret store) passes ``sign=None`` and writes unsigned, which only a relay verifying nothing publishes.

**Delivery is the relay's.** A row once written is published within the relay's period, through any outage of the bus,
and stored once under its ``event_id``; an event whose row could not be written is lost, counted (``no_row``) and logged.
With control emission disabled this is a no-op that writes nothing, never a half-configured path pretending to emit.
"""

import logging
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError

from lakehouse.database import Database
from lakehouse.events.cloud_events import control_envelope
from lakehouse.events.control_events import CatalogControlEvent, ControlAction, ControlObjectType
from lakehouse.events.owed_rows import owe_event
from lakehouse.events.undelivered import Undelivered


log = logging.getLogger(__name__)

#: Signs one control event as the emitting service: given the JSON the bus will carry, read back, it returns a copy
#: carrying `rask_signature` (`lakehouse.events.signing.attach_control_signature` over the service's own key), and raises
#: `SigningKeyUnavailableError` while that key is unresolved. A callable because the key is the emitting service's own:
#: the service binds it, and one with no signing identity passes no signer at all.
type ControlSign = Callable[[dict[str, Any]], dict[str, Any]]


# Runtime-checkable because a pydantic field typed by it is validated with `isinstance` (`arbitrary_types_allowed`), and
# maintenance's purge run holds its emitter in one.
@runtime_checkable
class ControlEmitter(Protocol):
    """Emit one control-plane change-event. Total (never raises): a failure loses the event, never fails the change."""

    async def emit(self, event: CatalogControlEvent) -> None: ...


class NoopControlEmitter:
    """The off state (control emission disabled). Every emit is a no-op."""

    async def emit(self, event: CatalogControlEvent) -> None:
        del event  # off state: no-op (`del`, not a per-line ARG002 suppression, so BOTH ruff and ty accept the unused arg;
        # the param must stay named `event` to structurally match the ControlEmitter protocol)


class OwedControlEmitter:
    """Write each control event, signed by ``sign``, as a row of ``rask.events_owed`` on ``database`` for the catalog's
    relay to publish.

    ``service`` names the emitting service for telemetry: the counter is ``<service>.control_emit.failed``.
    """

    def __init__(self, database: Database, *, service: str, sign: ControlSign | None) -> None:
        self._database = database
        #: This service's signer, or None for a service with no signing identity, which writes unsigned.
        self._sign = sign
        # What this description SAYS is load-bearing: an operator reads it to decide whether a rising count lost anything.
        self._undelivered = Undelivered(
            service,
            "control",
            description=(
                f"{service} control-plane events that no row holds for the catalog's relay, by `reason`: `no_row` (the "
                "catalog's database did not take the row) or `unsigned` (this service's signing key is unresolved, or it "
                "cannot sign the event at all). The change ITSELF still happened and is audited, and the event is LOST: "
                "a pipeline whose next step wakes on a control event and does NOT poll loses that hop outright. Which "
                "action is the log line's to say."
            ),
            publishes=False,
        )

    async def emit(self, event: CatalogControlEvent) -> None:
        """Write one control event owed, signed when this service signs.

        Swallows every failure, and that part is deliberate: this is called after the change has already happened and
        been audited, so raising here would fail a change that cannot be undone. An event this service cannot sign is
        WITHHELD: no row is written, counted under `reason="unsigned"` and logged with its action and `event_id`, since
        the relay would refuse it. A write whose commit got no answer may have landed; it is counted as `no_row`, and
        the relay publishes the row if it did.
        """
        wire = event.model_dump(mode="json")
        if self._sign is not None:
            try:
                wire = self._sign(wire)
            except Exception as exc:  # noqa: BLE001 — after the change, swallows all; _record_unowed logs exc_info
                self._undelivered.withheld("unsigned")
                _record_unowed(event, exc, said="control_emit_withheld_unsigned")
                return
        try:
            async with self._database.writing() as session:
                await owe_event(session, control_envelope(wire), topic="control")
        except Exception as exc:  # noqa: BLE001 — after the change, swallows all; _record_unowed logs exc_info
            self._undelivered.unowed()
            _record_unowed(event, exc, said="control_event_unowed")


def _record_unowed(event: CatalogControlEvent, error: Exception, *, said: str) -> None:
    """Log an event no row holds."""
    log.warning(
        said,
        extra={"action": event.action, "event_id": event.event_id, "object_id": event.object_id, "error": str(error)},
        exc_info=error,
    )


def make_control_emitter(*, enabled: bool, database: Database, service: str, sign: ControlSign | None) -> ControlEmitter:
    """The chosen control emitter: rows on ``database`` when enabled, else the no-op.

    ``sign`` has no default, so every producer states whether it signs: None writes unsigned, which only a relay
    verifying nothing publishes."""
    if enabled:
        return OwedControlEmitter(database, service=service, sign=sign)
    return NoopControlEmitter()


async def emit_control(
    emitter: ControlEmitter,
    *,
    action: ControlAction,
    object_type: ControlObjectType,
    object_id: str,
    actor: str | None,
    extra: dict[str, Any] | None = None,
    object_name: str | None = None,
    object_uuid: str | None = None,
    namespace_uuid: str | None = None,
) -> None:
    """Build and emit a ``CatalogControlEvent`` (best-effort — the emitter swallows every error).

    Call at a mutation endpoint AFTER the backend/FGA change and its audit succeed, so a change that did
    not happen is never announced. Endpoints obtain ``emitter`` via their ``ControlEmitterDep``; the off
    state is a ``NoopControlEmitter``, so the call is always safe and needs no ``getattr`` guard.
    A table's or namespace's ``object_id`` is its uuid object (``table:<uuid>``), with its name in ``object_name``;
    ``object_uuid`` and ``namespace_uuid`` name it by the uuids the catalog minted (ADR 0173 §10, [[LH-524]]).
    ``actor`` must be the verified caller, ``user:`` and its principal key (e.g. ``user:dex~alice``), never a request-body value.

    ``extra["subject"]`` is load-bearing for a notifier: for a targeted action (a grant added or revoked, an erasure
    release scheduled, a principal deleted) it names the PERSON the event is about, and being named IS the targeting. It must
    be a real principal — a userset or the ``user:*`` wildcard addresses nobody.

    Fail-open covers the WHOLE path, not just the publish: the event construction is wrapped too, so an event its
    model refuses (a ``ValidationError``) never raises into, and 500s, a mutation that already committed. Such a
    build failure degrades to no live-refresh hint, exactly like a publish failure. Any other exception is a defect in
    the model and is not swallowed.
    """
    try:
        event = CatalogControlEvent(
            action=action,
            object_type=object_type,
            object_id=object_id,
            object_name=object_name,
            object_uuid=object_uuid,
            namespace_uuid=namespace_uuid,
            actor=actor,
            extra=extra or {},
        )
    except ValidationError as exc:
        log.warning(
            "control_event_build_failed",
            extra={"action": action, "object_id": object_id, "error": str(exc)},
            exc_info=exc,
        )
        return
    await emitter.emit(event)


__all__ = [
    "ControlEmitter",
    "ControlSign",
    "NoopControlEmitter",
    "OwedControlEmitter",
    "emit_control",
    "make_control_emitter",
]
