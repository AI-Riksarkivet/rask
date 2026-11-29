"""Best-effort control-plane change-event emission onto the bus, signed by the service that emits.

The publish half of :mod:`lakehouse.events.control_events`, which owns the wire model, for a producer that keeps no
row of what it owes: maintenance (the expired-trash purge destroys bytes and revokes grants). The catalog owes each of
its control events as a row of its own database and publishes from that row (`catalog.services.owed_control`), and
shares from here the event's builder (:func:`emit_control`), the signer's type and the off state's protocol.

**One implementation.** Maintenance may not import the catalog (declaring it would drag the catalog's whole
closure into that image), and ``lakehouse`` is importable by every service by construction, so the publish
half lives here once.

**Publish is inline-awaited and best-effort.** A mutation endpoint awaits it AFTER the backend/FGA
change and its audit succeed — so a change that did not happen is never announced — but every error is
swallowed and counted, so the bus being down can never fail the mutation. The fail-open posture matters
most where the caller cannot undo its work: maintenance's purge has already deleted bytes and revoked
tuples by the time it emits, and raising there would fail a reclamation that irreversibly happened.

**Signed at emit** ([[XC-078]]). A bus door authenticates whatever delivered an event, not the service
that wrote it, so the actor an event names is a claim until its signature proves which service stamped it. The
emitter signs each event with its service's own key through the injected ``sign`` (the service binds its own key into
it) before it publishes. Nothing unsigned leaves a signer: an event it cannot sign, its key unresolved or the event
without a canonical form, is WITHHELD and counted, while the signer reports itself not ready. A service run with no
signing identity (a stack with no secret store) passes ``sign=None`` and publishes unsigned, which only a door
verifying nothing acts on: every action has a signer (:func:`lakehouse.events.control_events.control_signer_role`).

**One seam to the broker.** Publishing goes over this process's own connection to the bus
(:func:`lakehouse.events.bus.publish_event`): one bounded attempt, with no retry, so an event the bus did not take is
lost and counted. Each catalog replica follows the topic by reading its stream by sequence (`catalog.api.control_lane`),
and the events poll reads the same stream (ADR 0216).

Two ways this fails SILENTLY in-cluster, named because "best-effort" hides them:

* the producer's bus user must hold the topic among its publish grants (the chart's ``nats.auth.users``), or the
  bus refuses every publish, which only this emitter's counter and log line show;
* with control emission disabled, or in a process the chart names no bus, this is a no-op that publishes
  nowhere — never a half-configured transport pretending to emit.
"""

import logging
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from pydantic import ValidationError

from lakehouse.events.bus import Bus, publish_event  # noqa: TID251 — the control emitter is a registered publish site
from lakehouse.events.cloud_events import control_envelope
from lakehouse.events.control_events import (
    CONTROL_TOPIC,
    CatalogControlEvent,
    ControlAction,
    ControlObjectType,
)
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
    """Emit one control-plane change-event. Total (never raises) — a bus failure degrades to no live
    refresh, never a failed mutation."""

    async def emit(self, event: CatalogControlEvent) -> None: ...


class NoopControlEmitter:
    """The off state (control emission disabled, or no bus to publish on). Every emit is a no-op."""

    async def emit(self, event: CatalogControlEvent) -> None:
        del event  # off state: no-op (`del`, not a per-line ARG002 suppression, so BOTH ruff and ty accept the unused arg;
        # the param must stay named `event` to structurally match the ControlEmitter protocol)


class BusControlEmitter:
    """Publish the event on the control topic over this process's connection to the bus, signed by ``sign``.

    Bounded by a tight per-publish timeout (a bus that does not answer must not pin the inline-awaited emit on a
    mutation request path) and fully best-effort — every error swallowed, counted and logged. The
    publish carries no ``authorization``: a subscriber learns which service stamped an event from its
    signature, because the bus says only which of its users published.

    ``service`` names the emitting service for telemetry ONLY. It is the single thing that differed
    between the two copies this module replaced, so it is a parameter rather than a reason to fork:
    the counter stays per-service (``<service>.control_emit.failed``) and an operator can still tell
    which producer's bus path is degrading.
    """

    def __init__(
        self,
        bus: Bus,
        *,
        topic: str,
        timeout_seconds: float,
        service: str,
        sign: ControlSign | None,
    ) -> None:
        self._bus = bus
        self._topic = topic
        self._timeout_seconds = timeout_seconds
        #: This service's signer, or None for a service with no signing identity, which publishes unsigned.
        self._sign = sign
        # What this description SAYS is load-bearing: an operator reads it to decide whether a rising count lost anything.
        self._undelivered = Undelivered(
            service,
            "control",
            description=(
                f"{service} control-plane emits that did not reach the bus, by `reason`: `publish` (the bus "
                "refused or timed out) or `unsigned` (this service's signing key is unresolved, or it cannot sign "
                "the event at all). The change ITSELF still happened and is audited, and the event is LOST: a console "
                "ring buffer or a tag-polling reader loses only a refresh hint, but a pipeline whose next step wakes on "
                "a control event and does NOT poll loses that hop outright. Which action is the log line's to say."
            ),
        )

    async def emit(self, event: CatalogControlEvent) -> None:
        """Publish one control event, signed when this service signs.

        Swallows every failure, and that part is deliberate: this is called after the change has already happened and
        been audited, so raising here would turn a delivered mutation into a 500 the caller retries. An event this
        service cannot sign, its key unresolved or the event without a canonical form, is WITHHELD: never published,
        counted under `reason="unsigned"` and logged with its action and `event_id`, since a door would refuse it.
        """
        wire = event.model_dump(mode="json")
        if self._sign is not None:
            try:
                wire = self._sign(wire)
            except Exception as exc:  # noqa: BLE001 — post-commit, swallows all; _record_undelivered logs exc_info
                self._undelivered.withheld("unsigned")
                _record_undelivered(event, exc, said="control_emit_withheld_unsigned")
                return
        try:
            await publish_event(self._bus, control_envelope(wire), topic=self._topic, timeout_seconds=self._timeout_seconds)
        except Exception as exc:  # noqa: BLE001 — post-commit, swallows all; _record_undelivered logs exc_info
            self._undelivered.unpublished(staged=False)
            _record_undelivered(event, exc, said="control_publish_failed")


def _record_undelivered(event: CatalogControlEvent, error: Exception, *, said: str) -> None:
    """Log an event that did not reach the bus, which nothing holds."""
    log.warning(
        said,
        extra={"action": event.action, "event_id": event.event_id, "object_id": event.object_id, "error": str(error), "staged": False},
        exc_info=error,
    )


def make_control_emitter(
    *,
    enabled: bool,
    bus: Bus | None,
    service: str,
    sign: ControlSign | None,
    topic: str = CONTROL_TOPIC,
    timeout_seconds: float,
) -> ControlEmitter:
    """The chosen control emitter: a publisher on the bus when enabled and the process holds a connection to it,
    else the no-op (dev/off, like lineage). Built once in the service's lifespan onto
    ``app.state.control_emitter``.

    ``sign`` has no default, so every producer states whether it signs: None publishes unsigned, which only a
    door verifying nothing acts on."""
    if enabled and bus is not None:
        return BusControlEmitter(bus, topic=topic, timeout_seconds=timeout_seconds, service=service, sign=sign)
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
    "BusControlEmitter",
    "ControlEmitter",
    "ControlSign",
    "NoopControlEmitter",
    "emit_control",
    "make_control_emitter",
]
