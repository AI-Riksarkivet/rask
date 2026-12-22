"""Turns the catalog's commit announcements into tasks on the work queue.

* A write or a registration holds its table's pass for `MAINTENANCE_COMMIT_PASS_DELAY_SECONDS`, unless one is held
  already, so a burst of commits makes one pass. An undrop needs the delay: it announces the table before it clears the
  trash record, and a pass that read the record in between would end the table's schedule.
* A drop queues the trash task of the table's uuid now.
* Every other operation is acknowledged and queues nothing.

The bus says who may publish, not who wrote an event. So the signature of every event the lane would act on is checked
first, as `RASK_SIGNATURE_DOORS` says.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from lakehouse.database import Database
from lakehouse.events.bus import processing
from lakehouse.events.bus_delivery import envelope_of
from lakehouse.events.door_verdict import DoorMode, DoorVerdict, judge
from lakehouse.events.lineage_events import LANCE_FACET, dataset_uuids
from lakehouse.events.published_keys import PublishedKeys
from lakehouse.events.signing import signature_of, verify_signature
from lakehouse.governed.signing_key import published_key_fetch
from lakehouse.naming import is_canonical_uuid
from maintenance.core.metrics import ArrivalOutcome, SignatureDoor, record_signature_refused, record_signature_would_refuse
from maintenance.services.naming import row_at
from maintenance.services.queue import TaskQueue
from maintenance.services.queue_wire import ARRIVALS_CONSUMER, Task


if TYPE_CHECKING:
    from lakehouse.governed.secrets import SecretStore
    from maintenance.core.config import MaintenanceSettings


log = logging.getLogger(__name__)

ARRIVAL_DOOR: Final[SignatureDoor] = "maintenance-arrival"
#: Bounds what an event's publisher can put into a log line.
_MAX_LOGGED_CHARS: Final = 300


#: Operations that need no pass: a declared table holds no data yet, a deregistration and a rename move no bytes, and
#: `expire_versions` is maintenance's own run.
_UNTOUCHED: Final = frozenset({"declare_table", "deregister_table", "rename_table", "expire_versions"})
_DROP: Final = "drop_table"


class LaneTask(BaseModel):
    """The task one event asks for: a table's pass, held for the delay, or a dropped table's trash task, queued now."""

    kind: Literal["table", "trash"]
    #: `None` when the event names none; the table's row at `location` then gives it.
    uuid: str | None = None
    #: Empty for a drop.
    location: str = ""


def lane_task(event: object) -> LaneTask | None:
    """The task `event` asks for, or `None` to acknowledge it and do nothing.

    The events selected here are exactly those whose signature is checked. An event that cannot be read gives `None`
    rather than an error, since an error would deliver it again forever. So does a write that names no location, a drop
    that names no uuid, and a uuid that is not one.
    """
    if not isinstance(event, dict):
        return None
    if isinstance(dataset := event.get("dataset"), dict):
        return _dropped(dataset)
    run = event.get("run")
    facets = run.get("facets") if isinstance(run, dict) else None
    lance = facets.get(LANCE_FACET) if isinstance(facets, dict) else None
    operation = lance.get("operation") if isinstance(lance, dict) else None
    if not isinstance(operation, str) or operation in _UNTOUCHED or (output := _first_output(event)) is None:
        return None
    uuid = dataset_uuids(output).table_uuid
    if uuid is not None and not is_canonical_uuid(uuid):
        return None
    if operation == _DROP:
        return LaneTask(kind="trash", uuid=uuid) if uuid else None
    if (location := _location_of(output)) is None:
        return None
    return LaneTask(kind="table", uuid=uuid, location=location)


def _dropped(dataset: Mapping[str, object]) -> LaneTask | None:
    """The trash task of a dropped table's `DatasetEvent`, the form the catalog announces a change that wrote no rows in."""
    facets = dataset.get("facets")
    lance = facets.get(LANCE_FACET) if isinstance(facets, dict) else None
    if not isinstance(lance, dict) or lance.get("operation") != _DROP:
        return None
    uuid = dataset_uuids(dataset).table_uuid
    return LaneTask(kind="trash", uuid=uuid) if uuid is not None and is_canonical_uuid(uuid) else None


def _first_output(event: Mapping[str, object]) -> dict[str, Any] | None:
    """The event's first named output. A catalog event is about one table."""
    outputs = event.get("outputs")
    if not isinstance(outputs, list):
        return None
    return next((output for output in outputs if isinstance(output, dict) and isinstance(output.get("name"), str) and output["name"]), None)


def _location_of(output: Mapping[str, object]) -> str | None:
    """The output's URI from its `dataSource` facet, which a producer other than the catalog may leave out."""
    facets = output.get("facets")
    source = facets.get("dataSource") if isinstance(facets, dict) else None
    uri = source.get("uri") if isinstance(source, dict) else None
    return uri if isinstance(uri, str) and uri else None


def _bounded(value: object) -> str | None:
    """A string cut to `_MAX_LOGGED_CHARS`; anything else is `None`."""
    if not isinstance(value, str):
        return None
    return value if len(value) <= _MAX_LOGGED_CHARS else f"{value[:_MAX_LOGGED_CHARS]}..."


class Arrivals:
    """Checks each commit announcement one replica is delivered and queues the task it asks for."""

    def __init__(self, settings: MaintenanceSettings, queue: TaskQueue, *, secrets: SecretStore | None, database: Database) -> None:
        self._settings = settings
        self._queue = queue
        self._database = database
        self._secrets = secrets
        #: Built on first use and kept, so its cache outlives one delivery.
        self._keys: PublishedKeys | None = None

    async def hold_task(self, body: bytes) -> ArrivalOutcome:
        """Queue or hold the task the announcement `body` asks for.

        Whatever outcome this returns, the delivery is to be acknowledged: another delivery would not change an event the
        lane ignores or refuses.

        Raises:
            ValueError: `body` is no event envelope.
            OSError: The signer's published keys, or the table's row at the write's location, could not be read.
            QueueUnavailableError: The bus did not take the task.
        """
        envelope = envelope_of(body)
        if envelope is None:
            raise ValueError("a commit announcement's body is no event envelope")
        arrived = envelope.get("data", envelope)
        lane = lane_task(arrived)
        if lane is None:
            return "ignored"
        with processing(self._settings.lineage_topic, envelope, consumer=ARRIVALS_CONSUMER):
            verdict = await self._judged(arrived, event_id=envelope.get("id"))
            if verdict.retry:
                raise ConnectionError("the keys the announcement's signer publishes could not be read")
            if not verdict.act:
                return "refused"
            return await self._held(lane)

    async def _held(self, lane: LaneTask) -> ArrivalOutcome:
        uuid = lane.uuid or await run_in_threadpool(self._claimed_uuid, lane.location)
        if uuid is None:
            return "ignored"
        task = Task(kind=lane.kind, uuid=uuid, location=lane.location)
        if task.kind == "table":
            held = await self._queue.follow_up(task, datetime.now(UTC) + timedelta(seconds=self._settings.commit_pass_delay_seconds))
        else:
            held = await self._queue.enqueue(task)
        return "held" if held else "covered"

    def _claimed_uuid(self, location: str) -> str | None:
        """The uuid of the table whose row holds `location`, or `None`. Blocking.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        held = row_at(self._database, location)
        return held.uuid if held is not None else None

    async def _judged(self, arrived: Mapping[str, object], *, event_id: object) -> DoorVerdict:
        """Check the event's signature as the configured mode says, and log and count any verdict but a pass.

        Pass the event exactly as it arrived: the signature covers the document its producer published.
        """
        mode = self._settings.signature_doors
        if mode is DoorMode.OFF:
            return DoorVerdict(act=True)
        if self._keys is None:
            self._keys = PublishedKeys(published_key_fetch(self._secrets))
        claim = signature_of(arrived)
        source = self._keys.for_event(claim.kid if claim else None)
        signers, delegators = self._settings.event_signers, self._settings.event_delegators
        verdict = await run_in_threadpool(judge, lambda: verify_signature(arrived, source=source, signers=signers, delegators=delegators), mode)
        run = arrived.get("run")
        subject = {
            "door": ARRIVAL_DOOR,
            "identity": _bounded(claim.identity) if claim else None,
            "event_id": _bounded(event_id),
            "run_id": _bounded(run.get("runId")) if isinstance(run, dict) else None,
        }
        if verdict.refused is not None:
            record_signature_refused(door=ARRIVAL_DOOR, reason=verdict.refused)
            log.warning("maintenance_signature_refused", extra={**subject, "reason": verdict.refused})
        elif verdict.observed is not None:
            record_signature_would_refuse(door=ARRIVAL_DOOR, reason=verdict.observed)
            log.warning("maintenance_signature_would_refuse", extra={**subject, "reason": verdict.observed})
        elif verdict.retry:
            log.warning("maintenance_signature_keys_unavailable", extra=subject)
        return verdict
