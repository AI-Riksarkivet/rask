"""The tick that deletes the `Idempotency-Key` rows past their lifetime ([[LH-576]], ADR 0230 §1).

A key's row is kept for the lifetime its last write set (``expires_at``), so a resend inside it is answered from the
row, and one after it runs as a new request. This tick deletes the rows past it in bounded batches, never one an attempt
holds (`catalog.services.idempotency_records.expire`). It runs on the catalog's own timer (`catalog.api.timers`), once a
window whatever the replica count, and a tick that leaves rows past its batches leaves them for the next.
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

#: How many rows one delete takes, each batch its own short transaction.
BATCH_LIMIT: Final = 1_000
#: How many batches one tick deletes at most, so a tick stays bounded however far the rows ran ahead of it.
BATCHES_PER_TICK: Final = 20

_meter = metrics.get_meter("lance.catalog")
_expired = _meter.create_counter("catalog.idempotency_keys.expired", unit="{key}", description="Idempotency-Key rows deleted past their lifetime.")


class IdempotencyExpiryTick(BaseModel):
    """What one tick did."""

    expired: int = 0
    #: Whether the tick stopped at its batch cap with rows still past their lifetime.
    capped: bool = False


async def tick(ctx: Tick) -> IdempotencyExpiryTick:
    """Delete the rows past their lifetime, :data:`BATCH_LIMIT` at a time, at most :data:`BATCHES_PER_TICK` batches."""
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
