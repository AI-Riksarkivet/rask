"""When the bus delivers a task that was held for later, and one that failed.

A NATS schedule counts whole seconds, so a time between two is rounded up: a task that fired early would only hold itself
again. Retries are spread at random, or all tasks that failed in one store outage would come back in the same second.
"""

import random
from datetime import UTC, datetime

import pytest

from maintenance.services.queue import at_schedule
from maintenance.services.queue_worker import redelivery_delay


@pytest.mark.parametrize(
    ("at", "held"),
    [
        pytest.param(datetime(2026, 11, 12, 10, 0, 0, tzinfo=UTC), "@at 2026-11-12T10:00:00Z", id="on-a-second"),
        pytest.param(datetime(2026, 11, 12, 10, 0, 0, 1, tzinfo=UTC), "@at 2026-11-12T10:00:01Z", id="past-a-second"),
    ],
)
def test_a_held_time_is_never_short_of_the_instant_asked_for(at: datetime, held: str) -> None:
    assert at_schedule(at) == held


def test_a_failed_deliverys_retry_is_drawn_beneath_its_growing_bound() -> None:
    random.seed(20261112)

    third = [redelivery_delay(3) for _ in range(200)]
    late = [redelivery_delay(40) for _ in range(200)]

    assert (min(third) < 15.0, max(third) > 45.0, max(third) <= 60.0) == (True, True, True), third
    assert (min(late) < 225.0, max(late) > 675.0, max(late) <= 900.0) == (True, True, True), late
