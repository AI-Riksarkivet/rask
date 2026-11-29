"""The relay of the events the catalog owes the bus: the backstop of every door's own publish (ADR 0230 §7).

A door publishes its event once its transaction commits; a publish the bus did not take, and a door that died before it
published, leave the row owed (`catalog.services.owed_control`). The relay is one catalog timer
(``catalog-events-relay``), run by one replica a window and held in a read-only window like the others. Each tick it
prunes the rows sent longer ago than git keeps them, reads the rows owed longer than a short grace (the door's own
publish is in flight within it), in the order they were written and at most a batch, publishes the envelope each row
holds, as it was written, under its ``event_id`` as the message id (`catalog.services.owed_control.publish_owed`, the one
publish a door makes too), and marks it sent. It holds no transaction across a bus call. A publish twice inside the
stream's duplicate window is stored once; past it, a reader keys on ``event_id``.

**IT DELIVERS ONLY WHAT THIS CATALOG SIGNED, AND SIGNS NOTHING** ([[XC-078]]). A row proves nothing about who wrote it, so
the relay verifies each control event as signed by THIS catalog's own identity, against the keys that identity publishes,
and publishes the row as it is. What it does with a row:

* verified and taken by the bus: marked sent;
* not an envelope of a control event, not signed by this catalog, one the bus can never carry (the publish seam's own
  size refusal, before any I/O), or one whose id the stream holds for another event: marked refused with its reason,
  kept and listed at the refused events door, and the pass goes on;
* the published keys cannot be read, or the bus is away: the pass stops and every row stays owed.

A catalog that does not sign has no key to verify against and adds nothing to what it forwards: it delivers what parses.

**WHAT IT MEASURES** is what the catalog owes on the database's clock, after each pass: the rows owed, how long the oldest
has been, and the rows refused, reported by the replica that ran the window and forgotten by one another ran, and by one
whose tick failed.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError

from catalog.api.dependencies import app_wire
from catalog.api.ticks import Tick
from catalog.core.config import Settings
from catalog.services import events_owed
from catalog.services.events_owed import Backlog, OwedEvent
from catalog.services.owed_control import bounded, publish_owed
from lakehouse.database import Database
from lakehouse.events.bus import Bus, BusUnavailableError, MessageIdTakenError
from lakehouse.events.cloud_events import CloudEvent, control_envelope
from lakehouse.events.published_keys import PublishedKeys
from lakehouse.events.signing import KeySourceUnavailableError, SignatureError, SigningKey, VerifiedSignature, control_signature_of, verify_control_signature
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import SIGNING_STATE, SigningKeyHolder, published_key_fetch


log = logging.getLogger(__name__)

__all__ = [
    "BATCH_LIMIT",
    "EventsRelayReport",
    "attach_published_keys",
    "create_series",
    "forget_backlog",
    "published_keys",
    "tick",
]

#: Checks one control event as THIS catalog's: answers what its signature established, and raises `SignatureError` for
#: an event this catalog did not sign and `KeySourceUnavailableError` while the keys it publishes cannot be read.
#: Blocking, since a key read is a call to the secret store.
type OwedVerifier = Callable[[Mapping[str, Any]], VerifiedSignature]

#: How many owed events one tick reads. The control lane's rate is bounded by the catalog's changes, not by rows, so a
#: backlog drains over a few ticks, oldest first, and a tick's work stays bounded however long the bus was away.
BATCH_LIMIT: Final = 500


class EventsRelayReport(BaseModel):
    """One tick's findings, as its log line counts them."""

    model_config = ConfigDict(frozen=True)

    #: Owed rows published and marked sent.
    sent: int = 0
    #: Rows marked refused: no envelope, not signed by this catalog, one the bus can never carry, or one whose id the
    #: stream holds for another event.
    refused: int = 0
    #: Sent rows older than git keeps them, deleted.
    pruned: int = 0
    #: The pass stopped at a bus that took nothing, or at keys that could not be read; everything left stays owed.
    stopped: bool = False
    #: What the catalog owes after the pass.
    backlog: Backlog | None = None


def attach_published_keys(app: FastAPI, secrets: SecretStore | None) -> None:
    """Give ``app`` the one reader of its signers' published keys, which reads ``secrets``, this start's session with the
    secret store, when an event is verified. The catalog's start calls it, so each start reads through a cache of its own."""
    app.state.published_keys = PublishedKeys(published_key_fetch(secrets))


def published_keys(app: FastAPI) -> PublishedKeys:
    """This app's one key reader (:func:`attach_published_keys`), kept on the app so its cache outlives one tick.

    Shared by the relay and the control lane (`api/control_lane.py`), so both read the keys through one cache.
    """
    return app.state.published_keys


def _verifier(request: Request) -> OwedVerifier | None:
    """The check an owed control event passes before it goes out, or ``None`` for a catalog that does not sign.

    Signed by THIS catalog and nobody else: the identity of the holder the lifespan attached is the only signer and the
    only delegator, so a person actor verifies only under the delegation this catalog declares for the person it
    authenticated. A catalog wired no holder at all fails the tick (`app_wire`), never delivers a row unverified.
    """
    holder = app_wire(request, SIGNING_STATE, SigningKeyHolder[SigningKey], none_is_off=True)
    if holder is None:
        return None
    keys = published_keys(request.app)
    own = frozenset({holder.identity})

    def verify(envelope: Mapping[str, Any]) -> VerifiedSignature:
        claim = control_signature_of(envelope)
        return verify_control_signature(envelope, source=keys.for_event(claim.kid if claim else None), signers=own, delegators=own)

    return verify


# --- What the catalog owes, as the replica that ran the last window measured it. Observed, so a replica that did not
# run the window reports nothing rather than a reading as old as its last window.
_measured: dict[str, Backlog] = {}
_BACKLOG: Final = "backlog"


def _observe(read: Callable[[Backlog], float]) -> Callable[[metrics.CallbackOptions], list[metrics.Observation]]:
    def observe(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
        measured = _measured.get(_BACKLOG)
        return [] if measured is None else [metrics.Observation(read(measured))]

    return observe


class _Instruments(BaseModel):
    """What a tick counts on; what the catalog owes is observed from the last measurement (:data:`_measured`)."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    refused: metrics.Counter


def _instruments(meter: metrics.Meter) -> _Instruments:
    """The relay's metrics, made on ``meter``."""
    meter.create_observable_gauge(
        "catalog.events_owed.owed",
        callbacks=[_observe(lambda backlog: backlog.owed)],
        unit="{event}",
        description="Events the catalog owes the bus and has not sent, as the relay last measured them: a change happened and its event has not reached the bus.",
    )
    meter.create_observable_gauge(
        "catalog.events_owed.oldest_age",
        callbacks=[_observe(lambda backlog: backlog.oldest_owed_seconds)],
        unit="s",
        description="How long the oldest event the catalog owes the bus has been owed, on the database's clock: 0 when it owes none.",
    )
    meter.create_observable_gauge(
        "catalog.events_owed.refused",
        callbacks=[_observe(lambda backlog: backlog.refused)],
        unit="{event}",
        description="Events the bus can never take, kept and listed at the refused events door until an operator asks for each again.",
    )
    return _Instruments(
        refused=meter.create_counter(
            "catalog.events_owed.refusals",
            unit="{event}",
            description="Owed events the relay marked refused, by why (`lance.catalog.reason`): `invalid`, `signature`, `oversize` or `duplicate`.",
        )
    )


_INSTRUMENTS: Final = _instruments(metrics.get_meter("lance.catalog"))


def create_series() -> None:
    """Create every refusal reason's series at 0, so the first refusal of each is an increase."""
    for reason in ("invalid", "signature", "identity", "oversize", "duplicate"):
        _INSTRUMENTS.refused.add(0, {"lance.catalog.reason": reason})


def forget_backlog() -> None:
    """Report no measurement from this replica: another ran the window, and its reading is the one that holds."""
    _measured.pop(_BACKLOG, None)


class _Relay(BaseModel):
    """What relaying a row goes through: the database, the bus, the check it passes, and the settings."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    database: Database
    bus: Bus
    verify: OwedVerifier | None
    settings: Settings


async def _refuse(relay: _Relay, owed: OwedEvent, *, reason: str, detail: str) -> int:
    """Mark ``owed`` refused for ``reason``; 1 when it was still owed."""
    async with relay.database.writing() as session:
        refused = await events_owed.mark_refused(session, owed.event_id, reason=f"{reason}: {detail}")
    log.warning("event_owed_refused", extra={"event_id": bounded(owed.event_id), "reason": reason, "detail": bounded(detail)})
    if refused:
        _INSTRUMENTS.refused.add(1, {"lance.catalog.reason": reason})
    return int(refused)


class _NotTheRowsEventError(Exception):
    """A row holds an envelope, or an event, under an id other than the row's own."""


async def _check(relay: _Relay, owed: OwedEvent) -> None:
    """Check the row ``owed`` as this catalog's before it goes out: an envelope, of a control event where its topic is the
    control lane's, under the row's own id, signed by this catalog where the catalog signs. Nothing of the row is rewritten by the check.

    Raises:
        ValidationError: The row holds no envelope, or no control event where its topic is the control lane's.
        SignatureError: This catalog did not sign the control event it holds.
        _NotTheRowsEventError: The envelope or its event carries another id than the row's.
        KeySourceUnavailableError: The keys the catalog publishes cannot be read.
    """
    held = CloudEvent.model_validate_json(owed.body)
    if held.id != owed.event_id:
        # The row's id is the message id the stream deduplicates on: an envelope under another row's id would go out as
        # a new message, a signed event replayed.
        raise _NotTheRowsEventError("the row's id is not its envelope's")
    if owed.topic != "control":
        return
    if control_envelope(held.data).id != held.id:
        raise _NotTheRowsEventError("the envelope's id is not its event's")
    if relay.verify is not None:
        await run_in_threadpool(relay.verify, held.data)


class _Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    sent: int = 0
    refused: int = 0
    stop: bool = False


async def _relay_one(relay: _Relay, owed: OwedEvent) -> _Outcome:
    """Verify, publish and mark one owed row, and say what that did."""
    try:
        await _check(relay, owed)
    except KeySourceUnavailableError as exc:
        log.warning("events_relay_keys_unavailable", extra={"event_id": bounded(owed.event_id), "error": bounded(str(exc))})
        return _Outcome(stop=True)
    except ValidationError as exc:
        return _Outcome(refused=await _refuse(relay, owed, reason="invalid", detail=f"{exc.error_count()} errors: {exc.errors()[0]['msg']}"))
    except SignatureError as exc:
        return _Outcome(refused=await _refuse(relay, owed, reason="signature", detail=str(exc.reason)))
    except _NotTheRowsEventError as exc:
        return _Outcome(refused=await _refuse(relay, owed, reason="identity", detail=str(exc)))
    try:
        await publish_owed(relay.bus, owed, lineage_topic=relay.settings.lineage_topic, timeout_seconds=relay.settings.publish_timeout_seconds)
    except ValueError as exc:
        # THE BUS CAN NEVER CARRY IT: the publish seam's own refusal, made before any I/O, so no later tick changes it.
        return _Outcome(refused=await _refuse(relay, owed, reason="oversize", detail=str(exc)))
    except MessageIdTakenError as exc:
        # The stream holds another event under this row's id: this row's own fault, which no other row shares, so it is
        # kept for an operator and the pass goes on.
        return _Outcome(refused=await _refuse(relay, owed, reason="duplicate", detail=str(exc)))
    except (TimeoutError, BusUnavailableError) as exc:
        # The bus is away: every row left stays owed for the next tick, rather than grinding the batch against it.
        log.warning("events_relay_publish_failed", extra={"event_id": bounded(owed.event_id), "error": bounded(f"{type(exc).__name__}: {exc}")})
        return _Outcome(stop=True)
    async with relay.database.writing() as session:
        await events_owed.mark_sent(session, [owed.event_id])
    return _Outcome(sent=1)


async def _relay_batch(relay: _Relay) -> _Outcome:
    """Relay one batch of what is owed, oldest written first, until the batch ends or the pass stops."""
    async with relay.database.reading() as session:
        batch = await events_owed.owed_batch(session, older_than_seconds=relay.settings.events_relay_grace_seconds, limit=BATCH_LIMIT)
    total = _Outcome()
    for owed in batch:
        outcome = await _relay_one(relay, owed)
        total = _Outcome(sent=total.sent + outcome.sent, refused=total.refused + outcome.refused, stop=outcome.stop)
        if outcome.stop:
            break
    return total


async def _measure(database: Database) -> Backlog:
    async with database.reading() as session:
        measured = await events_owed.backlog(session)
    _measured[_BACKLOG] = measured
    return measured


async def tick(ctx: Tick) -> EventsRelayReport:
    """One relay tick: prune what was sent long enough ago, relay what is owed, and measure what is left."""
    settings = ctx.settings
    database = app_wire(ctx.app, "database", Database)
    bus = app_wire(ctx.request, "bus", Bus, none_is_off=True)
    # Resolved before anything is read: a catalog wired no signing holder fails the tick whatever is owed.
    verify = _verifier(ctx.request)
    try:
        async with database.writing() as session:
            pruned = await events_owed.prune_sent(session, older_than_days=settings.events_sent_retention_days)
        if bus is None:
            # Nothing here can be delivered, and nothing is marked: the rows are the only copies.
            log.warning("events_relay_no_bus")
            total = _Outcome()
        else:
            total = await _relay_batch(_Relay(database=database, bus=bus, verify=verify, settings=settings))
        backlog = await _measure(database)
    except BaseException:
        # A tick that did not end, the database's outage among the causes: this replica's last reading says nothing about
        # what is owed now.
        forget_backlog()
        raise
    report = EventsRelayReport(sent=total.sent, refused=total.refused, pruned=pruned, stopped=total.stop, backlog=backlog)
    log.info(
        "events_relay_tick",
        extra={
            "sent": report.sent,
            "refused": report.refused,
            "pruned": pruned,
            "stopped": report.stopped,
            "owed": backlog.owed,
            "oldest_owed_seconds": backlog.oldest_owed_seconds,
        },
    )
    return report
