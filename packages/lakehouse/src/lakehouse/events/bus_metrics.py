"""The bus instruments: each publish, each publish refused before it was sent, and each followed message's handling.

Label values come from settings, constants or a closed set, never from a message, or a publisher could create series
without a limit.
"""

from collections.abc import Iterable, Mapping

from opentelemetry import metrics


_meter = metrics.get_meter("lance.bus")

_refused = _meter.create_counter(
    "bus.publish.refused",
    unit="{event}",
    description="Publishes the claim-check guard refused before anything was sent to the bus.",
)

_duration = _meter.create_histogram(
    "messaging.client.operation.duration",
    unit="s",
    description=(
        "How long each publish to the bus took, from the call to the stream's acknowledgement or the failure; "
        "`error.type` is set on a publish that was not delivered."
    ),
    # The boundaries OpenTelemetry's messaging conventions advise, in seconds. The SDK's defaults are spaced for
    # milliseconds, and every publish would land in the first bucket.
    explicit_bucket_boundaries_advisory=[0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10],
)


_deliveries = _meter.create_counter(
    "bus.deliveries",
    unit="{message}",
    description="Messages this process took from a followed subject, by the subject and how each one's handling ended.",
)

_pulls_failed = _meter.create_counter(
    "bus.pulls.failed",
    unit="{pull}",
    description="Reads of a followed subject that the bus refused or dropped, by subject.",
)

_processing = _meter.create_histogram(
    "messaging.process.duration",
    unit="s",
    description="How long the handling of each delivery took, from the message's arrival to its settlement.",
    explicit_bucket_boundaries_advisory=[0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10],
)


def create_delivery_series(consumer: str, outcomes: Iterable[str]) -> None:
    """Create `consumer`'s delivery and failed-read series at 0.

    An alert reads a counter's increase, and a series whose first sample is 1 shows none.
    """
    for outcome in outcomes:
        _deliveries.add(0, {"lance.bus.consumer": consumer, "lance.bus.outcome": outcome})
    _pulls_failed.add(0, {"lance.bus.consumer": consumer})


def record_pull_failed(consumer: str) -> None:
    """Count one read of the subject `consumer` that the bus refused, dropped or did not answer."""
    _pulls_failed.add(1, {"lance.bus.consumer": consumer})


def record_delivery(consumer: str, outcome: str) -> None:
    """Count one followed message handled.

    Args:
        consumer: The subject the process follows.
        outcome: `taken`, or `failed` when the handling raised.
    """
    _deliveries.add(1, {"lance.bus.consumer": consumer, "lance.bus.outcome": outcome})


def record_processing(attributes: Mapping[str, str], seconds: float) -> None:
    """Record how long one delivery's handling took, under the messaging attributes of its consumer."""
    _processing.record(seconds, attributes)


def record_refusal(topic: str, reason: str) -> None:
    """Count one publish refused before anything was sent, by the rule that refused it."""
    _refused.add(1, {"lance.bus.topic": topic, "lance.bus.reason": reason})


def record_publish(attributes: Mapping[str, str], seconds: float, *, failure: str | None) -> None:
    """Record one publish.

    Args:
        attributes: The messaging attributes of the publish, its topic among them.
        seconds: From the call to the acknowledgement or the failure.
        failure: The class name of what it raised; `None` for a delivered publish.
    """
    _duration.record(seconds, {**attributes, "error.type": failure} if failure is not None else attributes)


__all__ = [
    "create_delivery_series",
    "record_delivery",
    "record_processing",
    "record_publish",
    "record_pull_failed",
    "record_refusal",
]
