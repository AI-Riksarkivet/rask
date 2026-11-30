"""The publish of the events the catalog owes the bus, one seam for both lanes (ADR 0230 §7).

Every event the catalog announces is a row of ``rask.events_owed`` (`catalog.services.events_owed`), its ``body`` the
signed envelope exactly as the bus carries it (:func:`owed_body`). Whatever sends a row, a door, the relay of events owed
(`catalog.api.events_relay`) or the commit reconcile (`catalog.api.commit_reconcile`), publishes that body through
:func:`publish_owed` under the row's ``event_id``, the message id the stream deduplicates on. :class:`OwedPublisher` is
the process's one publisher, built by the catalog's start on its connection to the bus and its database: a door owes an
event made outside the database in a transaction of its own and sends it (:meth:`OwedPublisher.owe`), sends a row its
change's transaction owed (:meth:`OwedPublisher.publish`, :meth:`OwedPublisher.mark_sent`), publishes an event no row
may hold (:meth:`OwedPublisher.direct`), and the commit reconcile announces a commit again by its row's state
(:meth:`OwedPublisher.reannounce`).

Nothing here holds a transaction across a publish, and nothing a door calls after its change raises into it.
"""

import json
import logging
from enum import StrEnum
from typing import Final

from lance_namespace import ServiceUnavailableError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, InstanceOf

from catalog.core.provenance_commits import Commit
from catalog.services import events_owed, provenance
from catalog.services.events_owed import OwedEvent
from lakehouse.database import Database
from lakehouse.events.bus import Bus, publish_event  # noqa: TID251 — the publish of an owed event is a registered publish site
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.control_events import CONTROL_TOPIC
from lakehouse.events.undelivered import Undelivered
from lakehouse.problems.ns_errors import CommitOutcomeUnknownError
from lakehouse.process.request_commits import LateCommitRefusedError


__all__ = ["Delivery", "OwedPublisher", "Reannounced", "Reannouncement", "bounded", "create_series", "owed_body", "publish_owed"]

log = logging.getLogger(__name__)

#: The most of a writer's own words (an event id, an action, an error) one log line carries.
_MAX_LOGGED_CHARS: Final = 300

#: What `catalog.lineage_emit.failed` says it counts, which an operator reads to judge what a rising count lost.
_LINEAGE_UNDELIVERED: Final = (
    "Catalog lineage events (a write's announcement, a filed lifecycle marker) that did not reach the bus when they were "
    "announced, by `reason`: `publish` (the bus refused or did not answer), `unsigned` (the catalog had no signing key, or "
    "the event no canonical form), `derive` (its run id could not be derived while the catalog's key was away), `unbuilt` "
    "(its envelope could not be built, a fault of the catalog's own) or `no_row` (the row that holds the event for the "
    "relay could not be written, counted however its publish went), and by `staged`: whether a row of events owed holds "
    "the event for the catalog's relay. A write's announcement no row holds reaches the bus, if its publish failed, only "
    "when the commit reconcile announces that version from the table's log; one a row holds waits for the relay."
)

_meter = metrics.get_meter("lance.catalog")
_provenance_unrecorded = _meter.create_counter(
    "catalog.provenance.unrecorded",
    unit="{commit}",
    description="Commits whose announcement the catalog published with no row behind it by design (an event it sends "
    "unsigned while it signs) and whose provenance the database did not take (ADR 0231): the lineage doors name no link "
    "of it, and the commit reconcile announces it again, recording its provenance then.",
)


def create_series() -> None:
    """Create ``catalog.provenance.unrecorded`` at 0 when the catalog starts, so its first count is an increase."""
    _provenance_unrecorded.add(0)


#: What keeps a row from being written that is an outage of the database or of the request, not a fault of the catalog:
#: the database not answering (503), a commit whose outcome it did not answer, and a request past its deadline.
_OUTAGES: Final = (ServiceUnavailableError, CommitOutcomeUnknownError, LateCommitRefusedError)


def bounded(text: str) -> str:
    """``text`` cut to what one log line carries of a writer's own words."""
    return text if len(text) <= _MAX_LOGGED_CHARS else f"{text[:_MAX_LOGGED_CHARS]}..."


def said(failure: BaseException) -> str:
    """``failure`` as one log line carries it: a bare ``TimeoutError()`` has no text, so its type leads."""
    return bounded(f"{type(failure).__name__}: {failure}")


def owed_body(envelope: CloudEvent) -> str:
    """``envelope`` as a row of events owed keeps it: the JSON the bus carries, with the trace it was written under."""
    return json.dumps(envelope.as_wire())


async def publish_owed(bus: Bus, owed: OwedEvent, *, lineage_topic: str, timeout_seconds: float) -> None:
    """Publish the envelope the row ``owed`` holds, as it was written: its attributes, its ``data`` and the trace it was
    written under, which the publish continues (`lakehouse.events.bus.publish_event`), under its ``event_id``. The one way
    a door, the relay and the commit reconcile publish an owed event.

    Raises:
        pydantic.ValidationError: The row holds no envelope.
        ValueError: The envelope is past the bus's size; nothing was sent.
        TimeoutError: The bus did not acknowledge in time.
        BusUnavailableError: No connection is up, or the bus refused the publish (`MessageIdTakenError` where it holds
            another message under the id).
    """
    topic = CONTROL_TOPIC if owed.topic == "control" else lineage_topic
    await publish_event(bus, CloudEvent.model_validate_json(owed.body), topic=topic, timeout_seconds=timeout_seconds)


class Delivery(BaseModel):
    """What one event's own send did: whether a row of events owed holds it for the relay, whether a row should have and
    could not be written (``no_row``), and what kept the bus from taking it, ``None`` where the bus took it or its row was
    settled already."""

    model_config = ConfigDict(frozen=True)

    owing: bool
    no_row: bool = False
    failure: InstanceOf[Exception] | None = None


class Reannounced(StrEnum):
    """What the commit reconcile's announcement of a commit did, by the state of the commit's row."""

    #: No row stood: one was written owed, published and taken.
    WRITTEN = "written"
    #: A row stands owed (or a door's filing stands intended, or the row just written was not taken): the relay sends
    #: it, so the reconcile counts nothing.
    PENDING = "pending"
    #: The row was sent, and its stored body was published again and taken.
    RESENT = "resent"
    #: The row was sent, and the bus did not take its stored body again.
    UNSENT = "unsent"
    #: The row was refused: an operator's to ask for again or end at the refused events door; nothing is published.
    REFUSED = "refused"


class Reannouncement(BaseModel):
    """What :meth:`OwedPublisher.reannounce` did, and what kept the bus from taking a publish it made."""

    model_config = ConfigDict(frozen=True)

    outcome: Reannounced
    failure: InstanceOf[Exception] | None = None


class OwedPublisher:
    """The process's publisher of the rows the catalog owes, on its connection to the bus and its database.

    Args:
        bus: This process's connection to the bus.
        database: The catalog's database, where each event is owed.
        timeout_seconds: How long one publish may take.
        lineage_topic: The lineage lane's topic, where a row of that lane is published.
    """

    def __init__(self, bus: Bus, database: Database, *, timeout_seconds: float, lineage_topic: str) -> None:
        self._bus = bus
        self._database = database
        self._timeout_seconds = timeout_seconds
        self._lineage_topic = lineage_topic
        #: The lineage lane's count of what did not reach the bus, which the lane's emitter and this publisher's sends of
        #: filed markers both count on.
        self.lineage_undelivered = Undelivered("catalog", "lineage", description=_LINEAGE_UNDELIVERED, withheld=("unsigned", "derive", "unbuilt"), unowed=True)

    async def publish(self, owed: OwedEvent) -> Exception | None:
        """Publish the row ``owed`` once; what kept the bus from taking it, ``None`` where it took it. Never raises."""
        try:
            await publish_owed(self._bus, owed, lineage_topic=self._lineage_topic, timeout_seconds=self._timeout_seconds)
        except Exception as exc:  # noqa: BLE001 — after the change: the bus's failure is never the request's, and the row stays owed
            return exc
        return None

    async def mark_sent(self, event_ids: list[str]) -> None:
        """Mark the rows ``event_ids`` sent; never raises. A row published and left unmarked is the relay's to send again,
        under its id, which the stream stores once inside its duplicate window."""
        if not event_ids:
            return
        try:
            async with self._database.writing() as session:
                await events_owed.mark_sent(session, event_ids)
        except Exception as exc:  # noqa: BLE001 — after the publish: an unmarked row is the relay's to send again, never the request's failure
            log.warning("event_owed_sent_unmarked", extra={"event_ids": event_ids[:20], "error": said(exc)})

    async def send(self, *owed: OwedEvent | None) -> None:
        """Publish what each lineage row ``owed`` holds once its transaction committed, and mark it sent; never raises. One
        the bus did not take stays owed for the relay, and is counted so."""
        published: list[str] = []
        for event in owed:
            if event is None:
                continue
            if (failure := await self.publish(event)) is None:
                published.append(event.event_id)
            else:
                self.lineage_undelivered.unpublished(staged=True)
                log.warning("event_owed_publish_failed", extra={"event_id": bounded(event.event_id), "error": said(failure)}, exc_info=failure)
        await self.mark_sent(published)

    async def owe(self, owed: OwedEvent, commit: Commit | None = None) -> Delivery:
        """Write ``owed`` in a transaction of its own, right after the change it announces, with the provenance of the
        ``commit`` it announces, then publish what its row holds and mark it sent; where no row can be written, publish
        ``owed`` once and hold no copy, and no provenance either: a commit has both or neither. Never raises: the change is
        made, and a publish the bus did not take leaves the row owed for the relay.

        A row of the id that stands already is the event: one owed is published as it holds it, and one sent or refused is
        published by nobody here.
        """
        try:
            async with self._database.writing() as session:
                held = await events_owed.owe(session, [owed])
                if commit is not None:
                    await provenance.record(session, commit)
        except Exception as exc:  # noqa: BLE001 — after the change: whatever kept the row from being written is never the request's
            # No row holds it, so the publish below is the only delivery it gets. An outage is expected and logged as one;
            # anything else (a refused statement, a fault) is the catalog's own and logged as an error.
            log.log(
                logging.WARNING if isinstance(exc, _OUTAGES) else logging.ERROR,
                "event_not_owed",
                extra={"event_id": bounded(owed.event_id), "topic": owed.topic, "error": said(exc)},
                exc_info=exc,
            )
            return Delivery(owing=False, no_row=True, failure=await self.publish(owed))
        if not held:
            return Delivery(owing=True)
        if (failure := await self.publish(held[0])) is not None:
            return Delivery(owing=True, failure=failure)
        await self.mark_sent([held[0].event_id])
        return Delivery(owing=True)

    async def direct(self, owed: OwedEvent, commit: Commit | None = None) -> Delivery:
        """Publish ``owed`` once with no row behind it, an event the relay could never prove the catalog's (one the catalog
        sends unsigned while it signs), and record the provenance of the ``commit`` it announces in a transaction of its
        own. Never raises: provenance the database did not take is logged."""
        if commit is not None:
            try:
                async with self._database.writing() as session:
                    await provenance.record(session, commit)
            except Exception as exc:  # noqa: BLE001 — after the change: provenance the database did not take is never the request's failure
                _provenance_unrecorded.add(1)
                log.log(
                    logging.WARNING if isinstance(exc, _OUTAGES) else logging.ERROR,
                    "provenance_not_recorded",
                    extra={"event_id": bounded(owed.event_id), "error": said(exc)},
                    exc_info=exc,
                )
        return Delivery(owing=False, failure=await self.publish(owed))

    async def reannounce(self, owed: OwedEvent, commit: Commit | None = None) -> Reannouncement:
        """Announce ``owed`` again for the commit reconcile, by the state of the row of its id: no row, written owed and
        published as a door would; a row owed, left to the relay; a row sent, its stored body published again, which the
        stream stores again outside its duplicate window and a reader records once by its key; a row refused, nothing. The
        provenance of the ``commit`` it announces is recorded in the same transaction whatever the row's state: every
        statement of it is idempotent.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer; nothing was announced.
            InternalError: The database refused the statement; nothing was announced.
        """
        async with self._database.writing() as session:
            held = await events_owed.hold(session, owed)
            if commit is not None:
                await provenance.record(session, commit)
        match held.state:
            case "owed" if held.written:
                if (failure := await self.publish(held.event)) is not None:
                    # Written and not taken: the row is the relay's to send, as any row owed is.
                    return Reannouncement(outcome=Reannounced.PENDING, failure=failure)
                await self.mark_sent([held.event.event_id])
                return Reannouncement(outcome=Reannounced.WRITTEN)
            case "sent":
                if (failure := await self.publish(held.event)) is not None:
                    return Reannouncement(outcome=Reannounced.UNSENT, failure=failure)
                return Reannouncement(outcome=Reannounced.RESENT)
            case "refused":
                return Reannouncement(outcome=Reannounced.REFUSED)
            case _:
                return Reannouncement(outcome=Reannounced.PENDING)
