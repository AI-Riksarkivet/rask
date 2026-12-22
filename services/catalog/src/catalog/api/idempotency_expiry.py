"""The tick that deletes `Idempotency-Key` rows past their lifetime, except one a running request holds.

A request resent after its row's lifetime runs as a new request.
"""

import logging
from typing import Final

from opentelemetry import metrics
from pydantic import BaseModel

from catalog.api.dependencies import app_wire
from catalog.api.ticks import Tick
from catalog.services import idempotency_records
from lakehouse.database import Database


log = logging.getLogger(__name__)

#: Seconds between two ticks of the timer.
PERIOD_SECONDS: Final = 300
#: Rows one delete takes, in a transaction of its own.
BATCH_LIMIT: Final = 1_000
#: The most batches one tick deletes; the rest wait for the next tick.
BATCHES_PER_TICK: Final = 20

_meter = metrics.get_meter("lance.catalog")
_expired = _meter.create_counter("catalog.idempotency_keys.expired", unit="{key}", description="Idempotency-Key rows deleted past their lifetime.")


class IdempotencyExpiryTick(BaseModel):
    """What one tick did."""

    expired: int = 0
    #: Whether the tick stopped at its batch cap with rows still past their lifetime.
    capped: bool = False


async def tick(ctx: Tick) -> IdempotencyExpiryTick:
    """Delete the rows past their lifetime, at most `BATCHES_PER_TICK` batches of `BATCH_LIMIT`."""
    database = app_wire(ctx.request, "database", Database)
    expired = 0
    for _ in range(BATCHES_PER_TICK):
        gone = await idempotency_records.expire(database, limit=BATCH_LIMIT)
        expired += gone
        if gone < BATCH_LIMIT:
            break
    else:
        log.warning("idempotency_expiry_capped", extra={"expired": expired})
        _expired.add(expired)
        return IdempotencyExpiryTick(expired=expired, capped=True)
    _expired.add(expired)
    return IdempotencyExpiryTick(expired=expired)
