"""Publishes the events the catalog owes the bus, each a row of `rask.events_owed` holding its signed envelope.

A row is published exactly as it is stored, under its `event_id`, which the stream deduplicates on. No transaction is held
open across a publish.
"""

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


__all__ = ["PUBLISH_TIMEOUT_SECONDS", "Delivery", "OwedPublisher", "Reannounced", "Reannouncement", "bounded", "create_series", "publish_owed"]

log = logging.getLogger(__name__)

#: How long one publish on the bus may take, so that a bus that does not answer cannot hold a request. The event stays owed.
PUBLISH_TIMEOUT_SECONDS: Final = 5.0

#: The most characters of an event id or an error one log line carries.
_MAX_LOGGED_CHARS: Final = 300

#: The description of the counter `catalog.lineage_emit.failed`.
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
    description="Commits announced by an event that names no author, so no row holds it, and whose provenance the database "
    "did not take. The lineage doors name no link of such a commit until the commit reconciler announces it again and "
    "records its provenance.",
)


def create_series() -> None:
    """Create `catalog.provenance.unrecorded` at 0, so that its first count shows as an increase."""
    _provenance_unrecorded.add(0)


#: The failures to write a row that are logged as warnings: the database did not answer, or the request ran out of time.
#: Anything else is a fault of the catalog and logged as an error.
_OUTAGES: Final = (ServiceUnavailableError, CommitOutcomeUnknownError, LateCommitRefusedError)


def bounded(text: str) -> str:
    """`text` cut to the length one log line carries."""
    return text if len(text) <= _MAX_LOGGED_CHARS else f"{text[:_MAX_LOGGED_CHARS]}..."


def said(failure: BaseException) -> str:
    """`failure` for a log line, led by its type because a bare `TimeoutError()` has no text."""
    return bounded(f"{type(failure).__name__}: {failure}")


async def publish_owed(bus: Bus, owed: OwedEvent, *, lineage_topic: str, timeout_seconds: float) -> None:
    """Publish the envelope the row `owed` holds, unchanged, continuing the trace it was written under.

    Raises:
        pydantic.ValidationError: The row holds no envelope.
        ValueError: The envelope is larger than the bus takes; nothing was sent.
        TimeoutError: The bus did not acknowledge in time.
        BusUnavailableError: No connection is up, or the bus refused the publish. `MessageIdTakenError` when it holds
            another message under the id.
    """
    topic = CONTROL_TOPIC if owed.topic == "control" else lineage_topic
    await publish_event(bus, CloudEvent.model_validate_json(owed.body), topic=topic, timeout_seconds=timeout_seconds)


class Delivery(BaseModel):
    """What announcing one event did."""

    model_config = ConfigDict(frozen=True)

    #: A row of the event stands, so the relay sends it if this publish failed.
    owing: bool
    #: A row should hold the event and could not be written.
    no_row: bool = False
    #: Why the bus did not take it. `None` when it did, or when nothing was published because the row was settled already.
    failure: InstanceOf[Exception] | None = None


class Reannounced(StrEnum):
    """What announcing a commit again did, by the state of its row."""

    #: No row stood. One was written and published.
    WRITTEN = "written"
    #: A row stands that the relay will send, or one a door filed and has not settled.
    PENDING = "pending"
    #: The row had been sent, and was published again.
    RESENT = "resent"
    #: The row had been sent, and the bus did not take it again.
    UNSENT = "unsent"
    #: The row was refused, which an operator settles. Nothing was published.
    REFUSED = "refused"


class Reannouncement(BaseModel):
    """What `OwedPublisher.reannounce` did, and why the bus did not take a publish it made."""

    model_config = ConfigDict(frozen=True)

    outcome: Reannounced
    failure: InstanceOf[Exception] | None = None


class OwedPublisher:
    """The process's one publisher of the rows the catalog owes. `timeout_seconds` bounds each publish."""

    def __init__(self, bus: Bus, database: Database, *, timeout_seconds: float, lineage_topic: str) -> None:
        self._bus = bus
        self._database = database
        self._timeout_seconds = timeout_seconds
        self._lineage_topic = lineage_topic
        #: Counts the lineage events that did not reach the bus. The lineage emitter adds to it too.
        self.lineage_undelivered = Undelivered(
            "catalog", "lineage", description=_LINEAGE_UNDELIVERED, withheld=("unsigned", "derive", "unbuilt"), publishes=True
        )

    async def publish(self, owed: OwedEvent) -> Exception | None:
        """Publish the row `owed` once, and answer why the bus did not take it, `None` when it did. Never raises."""
        try:
            await publish_owed(self._bus, owed, lineage_topic=self._lineage_topic, timeout_seconds=self._timeout_seconds)
        except Exception as exc:  # noqa: BLE001 — after the change: the bus's failure is never the request's, and the row stays owed
            return exc
        return None

    async def mark_sent(self, event_ids: list[str]) -> None:
        """Mark the rows `event_ids` sent. Never raises.

        The relay sends an unmarked row again under the same id, which the stream stores once inside its duplicate window.
        """
        if not event_ids:
            return
        try:
            async with self._database.writing() as session:
                await events_owed.mark_sent(session, event_ids)
        except Exception as exc:  # noqa: BLE001 — after the publish: an unmarked row is the relay's to send again, never the request's failure
            log.warning("event_owed_sent_unmarked", extra={"event_ids": event_ids[:20], "error": said(exc)})

    async def send(self, *owed: OwedEvent | None) -> None:
        """Publish each lineage row and mark it sent, once its transaction committed. Never raises.

        One the bus did not take stays owed for the relay, and is counted.
        """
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
        """Write `owed` and the provenance of the `commit` it announces in one transaction, then publish it. Never raises.

        If the transaction fails, neither the row nor the provenance is kept, and `owed` is published once. When a row of the
        id already stands, that row is what gets published, unless it was sent or refused.
        """
        try:
            async with self._database.writing() as session:
                held = await events_owed.owe(session, [owed])
                if commit is not None:
                    await provenance.record(session, commit)
        except Exception as exc:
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
        """Publish `owed` once with no row behind it, and record the provenance of the `commit` it announces. Never raises.

        For an unsigned event of a catalog that signs: the relay could not verify it, so no row may hold it.
        """
        if commit is not None:
            try:
                async with self._database.writing() as session:
                    await provenance.record(session, commit)
            except Exception as exc:
                _provenance_unrecorded.add(1)
                log.log(
                    logging.WARNING if isinstance(exc, _OUTAGES) else logging.ERROR,
                    "provenance_not_recorded",
                    extra={"event_id": bounded(owed.event_id), "error": said(exc)},
                    exc_info=exc,
                )
        return Delivery(owing=False, failure=await self.publish(owed))

    async def reannounce(self, owed: OwedEvent, commit: Commit | None = None) -> Reannouncement:
        """Announce a commit again, as `Reannounced` says for each state of its row, and record its provenance.

        May be called twice for one commit. A row sent before is published again, and outside its duplicate window the stream
        stores it twice, so a reader must drop the repeat by its id.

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
