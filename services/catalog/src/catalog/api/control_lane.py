"""Checks the signature of every control event on the bus, and counts the refused ones for the alert.

Any account that may publish on the topic can put an event there, so the actor it names is only a claim until the
signature proves it. `judge` is also the rule the events endpoint reads the stream by.

Events come one at a time, so waiting for the signing keys holds back every event behind. The lane therefore waits a
bounded time, and after a wait gives the next events up at once for `_WAIT_AGAIN_SECONDS`.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Final, get_args

from fastapi.concurrency import run_in_threadpool
from opentelemetry import metrics
from pydantic import ValidationError

from catalog.api.events_relay import published_keys
from catalog.services.owed_publisher import bounded
from lakehouse.events.bus_delivery import Delivery
from lakehouse.events.control_events import CONTROL_TOPIC, CatalogControlEvent, control_signer_role
from lakehouse.events.door_verdict import DoorMode, DoorVerdict
from lakehouse.events.door_verdict import judge as judge_door
from lakehouse.events.signing import RefusalReason, control_signature_of, verify_control_signature


if TYPE_CHECKING:
    from fastapi import FastAPI

    from catalog.core.config import Settings, SignatureDoorSettings


log = logging.getLogger(__name__)

#: The stream that keeps the topic, declared by the chart's stream Job.
STREAM: Final = "CATALOG_CONTROL"
TOPIC: Final = CONTROL_TOPIC
#: How many times an event is judged while its keys cannot be read, and how far apart. Together they must outlast the key
#: reader's own interval (`KEY_REFRESH_INTERVAL_SECONDS`), so that the last try reads the list again.
_KEY_READS: Final = 5
_KEY_READ_SECONDS: Final = 15.0
#: How long after a wait for keys the lane does not wait again: it then waits at most one minute in six.
_WAIT_AGAIN_SECONDS: Final = 300.0

_meter = metrics.get_meter("lance.catalog")
_signature_refused = _meter.create_counter(
    "catalog.signature.refused",
    unit="{event}",
    description="Control events whose signature the catalog refused, by reason.",
)
_signature_would_refuse = _meter.create_counter(
    "catalog.signature.would_refuse",
    unit="{event}",
    description="Control events the catalog's observing lane acted on that enforce would refuse, by reason (keys_unavailable: the keys could not be read).",
)


class KeysUnavailableError(RuntimeError):
    """The keys a control event's signature is checked against could not be read, so the event was not judged."""


def create_signature_refused_series() -> None:
    """Export every reason of `catalog.signature.refused` at 0, or the alert's `rate()` would miss the first refusal."""
    for reason in get_args(RefusalReason.__value__):
        _signature_refused.add(0, {"lance.catalog.reason": reason})


def control_event_in(delivery: Delivery) -> tuple[dict[str, Any], CatalogControlEvent] | None:
    """The control event in `delivery` and its data as delivered, which `judge` needs; `None`, logged, for any other message."""
    data = (delivery.envelope() or {}).get("data")
    try:
        event = CatalogControlEvent.model_validate(data)
    except (ValidationError, TypeError, ValueError) as exc:
        log.warning("control_event_invalid", extra={"error": str(exc)})
        return None
    return (data if isinstance(data, dict) else {}), event


async def judge(app: FastAPI, settings: SignatureDoorSettings, arrived: dict[str, Any], *, event: CatalogControlEvent) -> DoorVerdict:
    """Whether the signature on `event` proves it came from an account that may sign its action.

    Args:
        app: The app holding the published keys.
        settings: The signature settings.
        arrived: The event's data as delivered. A dump of `event` would hold defaults the signer never signed.
        event: The same data, validated.

    Returns:
        The verdict, with `retry` set when the keys could not be read.
    """
    mode = settings.signature_doors
    if mode is DoorMode.OFF:
        return DoorVerdict(act=True)
    signers = settings.control_signer_roles.get(control_signer_role(event.action), frozenset())
    claim = control_signature_of(arrived)
    source = published_keys(app).for_event(claim.kid if claim else None)
    return await run_in_threadpool(
        judge_door, lambda: verify_control_signature(arrived, source=source, signers=signers, delegators=settings.event_delegators), mode
    )


class ControlLane:
    """Judges each control event one replica reads, and counts what is refused."""

    def __init__(self, app: FastAPI, settings: Settings) -> None:
        self._app = app
        self._settings = settings
        #: When the last wait for keys ended, on the event loop's clock.
        self._waited_at: float | None = None

    async def handle(self, delivery: Delivery) -> None:
        """Judge the control event in `delivery`, and count it if it is refused.

        Raises:
            KeysUnavailableError: The keys could not be read in the time the lane waits.
        """
        carried = control_event_in(delivery)
        if carried is None:
            return
        arrived, event = carried
        logged = {"event_id": bounded(event.event_id), "action": event.action}
        verdict = await judge(self._app, self._settings, arrived, event=event)
        if verdict.retry:
            verdict = await self._judged_once_keys_answer(arrived, event, logged)
        self._counted(verdict, arrived, logged)

    async def _judged_once_keys_answer(self, arrived: dict[str, Any], event: CatalogControlEvent, logged: dict[str, Any]) -> DoorVerdict:
        """The verdict on an event whose keys could not be read, judged again every `_KEY_READ_SECONDS` until they are.

        Raises:
            KeysUnavailableError: No try could read them, or the lane waited less than `_WAIT_AGAIN_SECONDS` ago.
        """
        clock = asyncio.get_running_loop().time
        named = bounded(event.event_id)
        if self._waited_at is not None and clock() - self._waited_at < _WAIT_AGAIN_SECONDS:
            raise KeysUnavailableError(f"the keys control event {named} is checked against could not be read, and the lane waited for keys moments ago")
        log.warning("catalog_signature_keys_unavailable", extra=logged)
        try:
            for _ in range(_KEY_READS - 1):
                await asyncio.sleep(_KEY_READ_SECONDS)
                verdict = await judge(self._app, self._settings, arrived, event=event)
                if not verdict.retry:
                    return verdict
        finally:
            self._waited_at = clock()
        raise KeysUnavailableError(f"the keys control event {named} is checked against could not be read on {_KEY_READS} tries")

    @staticmethod
    def _counted(verdict: DoorVerdict, arrived: dict[str, Any], logged: dict[str, Any]) -> None:
        """Count and log what `verdict` refuses, or would refuse if signatures were enforced."""
        claim = control_signature_of(arrived)
        named = {**logged, "identity": bounded(claim.identity) if claim else None}
        if verdict.observed is not None:
            _signature_would_refuse.add(1, {"lance.catalog.reason": verdict.observed})
            log.warning("catalog_signature_would_refuse", extra={**named, "reason": verdict.observed})
        if verdict.refused is not None:
            _signature_refused.add(1, {"lance.catalog.reason": verdict.refused})
            log.warning("catalog_signature_refused", extra={**named, "reason": verdict.refused})


__all__ = ["STREAM", "TOPIC", "ControlLane", "KeysUnavailableError", "control_event_in", "create_signature_refused_series", "judge"]
