"""One message a process took from the bus, and the reading of its body as an envelope.

A body is whatever its publisher sent, so every reader goes through `envelope_of`, which bounds how deep it nests.
"""

import asyncio
import json
from typing import Any, Final

from pydantic import BaseModel, ConfigDict


#: How many levels a body may nest and still be read as an envelope; the envelope is the first. The parser accepts far
#: deeper values than the code that handles them afterwards: OpenTelemetry's log handler renders 491 levels and fails past
#: them.
MAX_ENVELOPE_DEPTH: Final = 300


class Delivery(BaseModel):
    """One message a process read from the bus."""

    model_config = ConfigDict(frozen=True)

    subject: str
    body: bytes
    #: The message's place in its stream.
    sequence: int
    #: How many times the bus has delivered it, this one included.
    attempt: int

    def envelope(self) -> dict[str, Any] | None:
        """The envelope the message carries, or `None` for a body that is none."""
        return envelope_of(self.body)


def envelope_of(body: bytes) -> dict[str, Any] | None:
    """The envelope `body` carries, or `None` when it is not JSON, not an object, or nested past `MAX_ENVELOPE_DEPTH`."""
    try:
        parsed = json.loads(body)
    except ValueError, RecursionError:
        return None
    return parsed if isinstance(parsed, dict) and _nests_within(parsed, MAX_ENVELOPE_DEPTH) else None


def _nests_within(value: object, levels: int) -> bool:
    """Whether `value` nests at most `levels` deep, walked level by level so the check itself cannot recurse too far."""
    holders = [value] if isinstance(value, (dict, list)) else []
    for _ in range(levels):
        if not holders:
            return True
        holders = [held for holder in holders for held in (holder.values() if isinstance(holder, dict) else holder) if isinstance(held, (dict, list))]
    return not holders


def being_cancelled() -> bool:
    """Whether the current task was asked to stop.

    A `CancelledError` raised while it was not comes from the work it awaited, and is that work's failure. A loop that
    let it through would end as if it had been stopped, and nothing would start it again.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


__all__ = [
    "MAX_ENVELOPE_DEPTH",
    "Delivery",
    "being_cancelled",
    "envelope_of",
]
