"""Samples the work queue's streams and consumers off the bus into the `maintenance.queue.*` gauges."""

import logging
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Final

from lakehouse.process.turns import loop_turn, turn_failed
from maintenance.core.metrics import record_consumer_backlog, record_consumer_unsampled, record_stream_depth, record_stream_unsampled
from maintenance.services.queue import QueueUnavailableError, TaskQueue
from maintenance.services.queue_wire import (
    ARRIVALS_CONSUMER,
    ARRIVALS_STREAM,
    DUE_CONSUMER,
    SCHEDULES_STREAM,
    STORE_EVENTS_CONSUMER,
    STORE_EVENTS_STREAM,
    TASK_CONSUMER,
    TASKS_STREAM,
)


log = logging.getLogger(__name__)

#: Each stream with whether its oldest message's age is read. A schedule is old because it is not due yet, so its age
#: says nothing.
SAMPLED_STREAMS: Final = ((TASKS_STREAM, True), (SCHEDULES_STREAM, False), (STORE_EVENTS_STREAM, True))
SAMPLED_CONSUMERS: Final = ((TASKS_STREAM, TASK_CONSUMER), (SCHEDULES_STREAM, DUE_CONSUMER), (STORE_EVENTS_STREAM, STORE_EVENTS_CONSUMER))
#: Added to the consumers only where the commit lane runs.
ARRIVALS_SAMPLED: Final = (ARRIVALS_STREAM, ARRIVALS_CONSUMER)
SAMPLE_SECONDS: Final = 15.0


def create_unsampled_series(consumers: Collection[tuple[str, str]]) -> None:
    """Export the unanswered reads of each sampled stream and of each of `consumers` at 0."""
    for stream, _ in SAMPLED_STREAMS:
        record_stream_unsampled(stream=stream, reads=0)
    for _, durable in consumers:
        record_consumer_unsampled(consumer=durable, reads=0)


@loop_turn()
async def sample_queue(queue: TaskQueue, consumers: Collection[tuple[str, str]] = SAMPLED_CONSUMERS) -> int:
    """Set the gauges of each sampled stream and of each of `consumers`, and return how many reads went unanswered.

    An unanswered read is logged and counted, and leaves its gauge at the last value.
    """
    unread = 0
    for stream, aged in SAMPLED_STREAMS:
        try:
            state = await queue.stream_state(stream)
        except QueueUnavailableError as exc:
            log.warning("maintenance_queue_unsampled", extra={"stream": stream, "error": str(exc)[:300]})
            record_stream_unsampled(stream=stream, reads=1)
            turn_failed(type(exc))
            unread += 1
            continue
        record_stream_unsampled(stream=stream, reads=0)
        record_stream_depth(stream=stream, messages=state.messages, oldest_seconds=state.oldest_seconds(datetime.now(UTC)) if aged else None)
    for stream, durable in consumers:
        try:
            backlog = await queue.consumer_state(stream, durable)
        except QueueUnavailableError as exc:
            log.warning("maintenance_queue_unsampled", extra={"consumer": durable, "error": str(exc)[:300]})
            record_consumer_unsampled(consumer=durable, reads=1)
            turn_failed(type(exc))
            unread += 1
            continue
        record_consumer_unsampled(consumer=durable, reads=0)
        record_consumer_backlog(consumer=durable, waiting=backlog.num_pending, ack_pending=backlog.num_ack_pending, redelivered=backlog.num_redelivered)
    return unread
