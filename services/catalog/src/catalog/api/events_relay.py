"""The timer that publishes the events a request committed but did not publish.

A row proves nothing about who wrote it, so each event is verified against its signer's published keys and sent as it was
written. The relay signs nothing (ADR 0230 §9). It holds no transaction across a call to the bus, OpenFGA or the store.
"""

import logging
from collections.abc import Callable, Mapping
from typing import Any, Final, cast, get_args

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError

from catalog.api import announcing
from catalog.api.announcing import FilingsSettled, get_announcer
from catalog.api.dependencies import Resolver, app_wire, get_fga_client
from catalog.api.ticks import Tick
from catalog.core.config import Settings
from catalog.services import announcement_intents, events_owed
from catalog.services.events_owed import Backlog, FilingCursor, OwedEvent
from catalog.services.owed_publisher import PUBLISH_TIMEOUT_SECONDS, bounded, publish_owed
from lakehouse.database import Database
from lakehouse.events.bus import Bus, BusUnavailableError, MessageIdTakenError
from lakehouse.events.cloud_events import CloudEvent, control_envelope
from lakehouse.events.control_events import CatalogControlEvent, control_signer_role
from lakehouse.events.owed_rows import EventTopic
from lakehouse.events.published_keys import PublishedKeys
from lakehouse.events.signing import (
    KeySourceUnavailableError,
    SignatureError,
    SigningKey,
    VerifiedSignature,
    control_signature_of,
    signature_of,
    verify_control_signature,
    verify_signature,
)
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import SIGNING_STATE, SigningKeyHolder, published_key_fetch


log = logging.getLogger(__name__)

__all__ = [
    "BATCH_LIMIT",
    "FILINGS_RESUME_STATE",
    "EventsRelayReport",
    "FilingsResume",
    "attach_filings_resume",
    "attach_published_keys",
    "create_series",
    "forget_backlog",
    "published_keys",
    "tick",
]

#: Verifies one event's signature. Raises `SignatureError` when no signer of the role it needs signed it, and
#: `KeySourceUnavailableError` while the published keys cannot be read. Blocking: it may call the secret store.
type OwedVerifier = Callable[[EventTopic, Mapping[str, Any]], VerifiedSignature]

#: Owed events one tick reads of each lane, so a tick stays bounded after a long outage of the bus.
BATCH_LIMIT: Final = 500
#: How long an event must have been owed before the relay publishes it. Within it the request's own publish may still be
#: in flight.
GRACE_SECONDS: Final[float] = 5


class EventsRelayReport(BaseModel):
    """What one tick did."""

    model_config = ConfigDict(frozen=True)

    #: Owed rows published and marked sent.
    sent: int = 0
    #: Rows that can never be published, marked refused.
    refused: int = 0
    #: Sent rows past their retention, deleted.
    pruned: int = 0
    #: Filings past their lease that were judged: events whose change landed are marked owed, the rest deleted.
    judged: int = 0
    #: Events of judged filings whose change did not land.
    unlanded: int = 0
    #: Filings past their lease left for a later tick: a request is at work on the object, or the judgement raised.
    left: int = 0
    #: Filings past their lease whose evidence could not be read, deleted.
    unreadable: int = 0
    #: A lane stopped because the bus took nothing or the published keys could not be read. The rest stays owed.
    stopped: bool = False
    #: Judging stopped at an outage of the store, OpenFGA or the database.
    interrupted: bool = False
    #: What is owed after the pass.
    backlog: Backlog | None = None


#: Key of the app's `FilingsResume` in `app.state`.
FILINGS_RESUME_STATE: Final = "filings_resume"


class FilingsResume(BaseModel):
    """Where the next pass over the filings starts, so one that is left does not block those behind it.

    `None` starts from the oldest.
    """

    next: FilingCursor | None = None


def attach_filings_resume(app: FastAPI) -> None:
    """Give `app` an empty resume point."""
    setattr(app.state, FILINGS_RESUME_STATE, FilingsResume())


def attach_published_keys(app: FastAPI, secrets: SecretStore | None) -> None:
    """Give `app` a caching reader of its signers' published keys, which reads through `secrets`."""
    app.state.published_keys = PublishedKeys(published_key_fetch(secrets))


def published_keys(app: FastAPI) -> PublishedKeys:
    """The app's one reader of published keys."""
    return cast("PublishedKeys", app.state.published_keys)  # Starlette's state is untyped


def _verifier(request: Request, settings: Settings) -> OwedVerifier | None:
    """The signature check for owed events, or `None` for a catalog configured not to sign.

    A control event must be signed by the role its action names, a lineage event by the catalog or maintenance. Only the
    catalog may sign for a person. An app with no signing holder attached raises, so no row goes out unverified by mistake.
    """
    holder = app_wire(request, SIGNING_STATE, SigningKeyHolder[SigningKey], none_is_off=True)
    if holder is None:
        return None
    keys = published_keys(request.app)
    own = frozenset({holder.identity})
    maintenance = settings.control_signer_roles.get("maintenance", frozenset())

    def verify(topic: EventTopic, event: Mapping[str, Any]) -> VerifiedSignature:
        if topic == "control":
            claim = control_signature_of(event)
            role = control_signer_role(CatalogControlEvent.model_validate(event).action)
            signers = own if role == "catalog" else maintenance
            delegators = own if role == "catalog" else frozenset[str]()
            return verify_control_signature(event, source=keys.for_event(claim.kid if claim else None), signers=signers, delegators=delegators)
        # An unsigned lineage event is refused, as a forged one is.
        signed = signature_of(event)
        return verify_signature(event, source=keys.for_event(signed.kid if signed else None), signers=own | maintenance, delegators=own)

    return verify


# The last measurement, empty on a replica that did not run the last window, which then reports nothing.
_measured: dict[str, Backlog] = {}
_BACKLOG: Final = "backlog"


def _observe(read: Callable[[Backlog], float]) -> Callable[[metrics.CallbackOptions], list[metrics.Observation]]:
    def observe(_options: metrics.CallbackOptions) -> list[metrics.Observation]:
        measured = _measured.get(_BACKLOG)
        return [] if measured is None else [metrics.Observation(read(measured))]

    return observe


class _Instruments(BaseModel):
    """The counters a tick adds to."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    refused: metrics.Counter


def _instruments(meter: metrics.Meter) -> _Instruments:
    """Create the relay's metrics on `meter`."""
    meter.create_observable_gauge(
        "catalog.events_owed.owed",
        callbacks=[_observe(lambda backlog: backlog.owed)],
        unit="{event}",
        description="Events of changes that happened and that have not reached the bus.",
    )
    meter.create_observable_gauge(
        "catalog.events_owed.oldest_age",
        callbacks=[_observe(lambda backlog: backlog.oldest_owed_seconds)],
        unit="s",
        description="How long the oldest unsent event has been owed to the bus. 0 when none is owed.",
    )
    meter.create_observable_gauge(
        "catalog.events_owed.refused",
        callbacks=[_observe(lambda backlog: backlog.refused)],
        unit="{event}",
        description="Events that will not be sent, listed at `GET /management/v1/events-owed/refused` until an operator asks for each again.",
    )
    meter.create_observable_gauge(
        "catalog.events_owed.oldest_intended_age",
        callbacks=[_observe(lambda backlog: backlog.oldest_intended_seconds)],
        unit="s",
        description="Age of the oldest event written before its change whose outcome is not yet known. 0 when there is none. "
        "One that keeps growing past the lease cannot be settled by the relay.",
    )
    return _Instruments(
        refused=meter.create_counter(
            "catalog.events_owed.refusals",
            unit="{event}",
            description="Owed events marked refused, by reason (`lance.catalog.reason`): `invalid`, `signature`, `identity`, `oversize` or `duplicate`.",
        )
    )


_INSTRUMENTS: Final = _instruments(metrics.get_meter("lance.catalog"))


def create_series() -> None:
    """Create each reason's series at 0, so the first of each is an increase."""
    for reason in ("invalid", "signature", "identity", "oversize", "duplicate"):
        _INSTRUMENTS.refused.add(0, {"lance.catalog.reason": reason})
    announcing.create_series()


def forget_backlog() -> None:
    """Stop reporting this replica's measurement, for when another replica ran the window."""
    _measured.pop(_BACKLOG, None)


class _Relay(BaseModel):
    """What relaying a row needs."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    database: Database
    bus: Bus
    verify: OwedVerifier | None
    settings: Settings


async def _refuse(relay: _Relay, owed: OwedEvent, *, reason: str, detail: str) -> int:
    """Mark `owed` refused for `reason`. 1 when it was still owed, else 0."""
    async with relay.database.writing() as session:
        refused = await events_owed.mark_refused(session, owed.event_id, reason=f"{reason}: {detail}")
    log.warning("event_owed_refused", extra={"event_id": bounded(owed.event_id), "reason": reason, "detail": bounded(detail)})
    if refused:
        _INSTRUMENTS.refused.add(1, {"lance.catalog.reason": reason})
    return int(refused)


class _NotTheRowsEventError(Exception):
    """A row's envelope, or the event in it, has another id than the row."""


async def _check(relay: _Relay, owed: OwedEvent) -> None:
    """Refuse a row that must not be published as it is.

    Raises:
        ValidationError: The row holds no envelope, or no control event on the control topic.
        SignatureError: No signer of the role the event needs signed it.
        _NotTheRowsEventError: The envelope or its event has another id than the row.
        KeySourceUnavailableError: The published keys cannot be read.
    """
    held = CloudEvent.model_validate_json(owed.body)
    if held.id != owed.event_id:
        # The stream deduplicates on the row's id, so a signed envelope copied to another row would be replayed as new.
        raise _NotTheRowsEventError("the row's id is not its envelope's")
    if owed.topic == "control" and control_envelope(held.data).id != held.id:
        raise _NotTheRowsEventError("the envelope's id is not its event's")
    if relay.verify is not None:
        await run_in_threadpool(relay.verify, owed.topic, held.data)


class _Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    sent: int = 0
    refused: int = 0
    stop: bool = False


async def _relay_one(relay: _Relay, owed: OwedEvent) -> _Outcome:
    """Verify, publish and mark one owed row. `stop` means the bus or the keys are away and the row stays owed."""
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
        await publish_owed(relay.bus, owed, lineage_topic=relay.settings.lineage_topic, timeout_seconds=PUBLISH_TIMEOUT_SECONDS)
    except ValueError as exc:
        # Refused for its size before any I/O, so a later tick would be refused as well.
        return _Outcome(refused=await _refuse(relay, owed, reason="oversize", detail=str(exc)))
    except MessageIdTakenError as exc:
        # The stream holds another event under this row's id.
        return _Outcome(refused=await _refuse(relay, owed, reason="duplicate", detail=str(exc)))
    except (TimeoutError, BusUnavailableError) as exc:
        log.warning("events_relay_publish_failed", extra={"event_id": bounded(owed.event_id), "error": bounded(f"{type(exc).__name__}: {exc}")})
        return _Outcome(stop=True)
    async with relay.database.writing() as session:
        await events_owed.mark_sent(session, [owed.event_id])
    return _Outcome(sent=1)


async def _relay_lanes(relay: _Relay, judged: list[OwedEvent]) -> _Outcome:
    """Relay each lane's batch. A lane that stops does not stop the other."""
    lanes = [await _relay_lane(relay, topic, [event for event in judged if event.topic == topic]) for topic in get_args(EventTopic.__value__)]
    return _Outcome(sent=sum(lane.sent for lane in lanes), refused=sum(lane.refused for lane in lanes), stop=any(lane.stop for lane in lanes))


async def _relay_lane(relay: _Relay, topic: EventTopic, judged: list[OwedEvent]) -> _Outcome:
    """Relay the events `judged` this tick, then one batch of those owed on `topic`, oldest first, until one says stop."""
    async with relay.database.reading() as session:
        owed = await events_owed.owed_batch(session, topic, older_than_seconds=GRACE_SECONDS, limit=BATCH_LIMIT)
    total = _Outcome()
    for event in [*judged, *(event for event in owed if event.event_id not in {j.event_id for j in judged})]:
        outcome = await _relay_one(relay, event)
        total = _Outcome(sent=total.sent + outcome.sent, refused=total.refused + outcome.refused, stop=outcome.stop)
        if outcome.stop:
            break
    return total


async def _measure(database: Database) -> Backlog:
    async with database.reading() as session:
        measured = await events_owed.backlog(session)
    _measured[_BACKLOG] = measured
    return measured


async def _judged(ctx: Tick, database: Database) -> FilingsSettled:
    """Settle the filings that stopped requests left past their lease.

    An outage of OpenFGA or the database ends the judging for this tick. A store that does not answer for one table
    leaves only that filing.
    """
    request, settings = ctx.request, ctx.settings
    resolver = Resolver(request, settings)
    announcer = await get_announcer(
        request,
        settings=settings,
        client=await get_fga_client(request),
        database=database,
        resolver=resolver,
        control=ctx.control,
    )
    resume = app_wire(ctx.app, FILINGS_RESUME_STATE, FilingsResume)
    try:
        settled = await announcer.settle_left(lease_seconds=announcement_intents.LEASE.total_seconds(), after=resume.next)
    except ServiceUnavailableError as exc:
        log.warning("events_relay_judging_stopped", extra={"error": bounded(f"{type(exc).__name__}: {exc}")})
        return FilingsSettled(interrupted=True)
    resume.next = settled.next
    return settled


async def tick(ctx: Tick) -> EventsRelayReport:
    """Prune old sent events, settle what stopped requests left, publish what is owed and measure the rest."""
    settings = ctx.settings
    database = app_wire(ctx.app, "database", Database)
    bus = app_wire(ctx.request, "bus", Bus, none_is_off=True)
    verify = _verifier(ctx.request, settings)
    try:
        async with database.writing() as session:
            pruned = await events_owed.prune_sent(session, older_than_days=settings.events_sent_retention_days)
        settled = await _judged(ctx, database)
        if bus is None:
            # The rows stay owed: they are the only copies. Debug, since a catalog configured with no bus gets here every tick.
            log.debug("events_relay_no_bus")
            total = _Outcome()
        else:
            total = await _relay_lanes(_Relay(database=database, bus=bus, verify=verify, settings=settings), settled.owed)
        backlog = await _measure(database)
    except BaseException:
        forget_backlog()
        raise
    report = EventsRelayReport(
        sent=total.sent,
        refused=total.refused,
        pruned=pruned,
        judged=settled.judged,
        unlanded=settled.unlanded,
        left=settled.left,
        unreadable=settled.unreadable,
        stopped=total.stop,
        interrupted=settled.interrupted,
        backlog=backlog,
    )
    # An idle tick logs nothing: the timer runs every few seconds.
    if report.sent or report.refused or pruned or settled.judged or settled.left or settled.unreadable or report.stopped or settled.interrupted:
        log.info(
            "events_relay_tick",
            extra={
                "sent": report.sent,
                "refused": report.refused,
                "pruned": pruned,
                "judged": settled.judged,
                "unlanded": settled.unlanded,
                "left": settled.left,
                "unreadable": settled.unreadable,
                "stopped": report.stopped,
                "interrupted": report.interrupted,
                "owed": backlog.owed,
                "oldest_owed_seconds": backlog.oldest_owed_seconds,
                "oldest_intended_seconds": backlog.oldest_intended_seconds,
            },
        )
    return report
