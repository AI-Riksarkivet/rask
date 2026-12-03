"""One message a process took from the bus, and what its body is read as ([[XC-199]]).

A delivery is its publisher's bytes: :func:`envelope_of` is the one reading of them as an envelope, bounded in how deep
it nests, for every reader of a followed subject, a stream page, and a publisher reading back what the stream kept under
its event's id. This module names no broker: `lakehouse.events.bus` hands a :class:`Delivery` to its reader.
"""

import asyncio
import json
from typing import Any, Final

from pydantic import BaseModel, ConfigDict


#: How deep a body nests and is still read as an envelope: the envelope is the first level, and each object or array
#: inside another is one more. A delivery is its publisher's bytes, and everything that reads one walks it: a model, a
#: serialiser, a log handler. Each walks by recursion within a
#: bound of its own, and a value just inside one reader's bound is past the next reader's. Measured in a task on CPython
#: 3.15.2, aarch64, 2026-11-25: `json.loads` reads an envelope whose id is 65,197 lists deep, and `str` of that id fails
#: past 26,080. Measured 2026-11-14 on CPython 3.13.15 and the libraries then locked: opentelemetry-sdk's log handler
#: renders a value 491 lists deep. 300 refuses nothing a door of the lakehouse accepts, and hands on nothing a reader of
#: it cannot walk.
MAX_ENVELOPE_DEPTH: Final = 300


class Delivery(BaseModel):
    """One message a process read from the bus."""

    model_config = ConfigDict(frozen=True)

    subject: str
    body: bytes
    #: Where the stream keeps the message.
    sequence: int
    #: How many times the bus has delivered it, this one included.
    attempt: int

    def envelope(self) -> dict[str, Any] | None:
        """The envelope the message carries, or None for a body that is none (:func:`envelope_of`)."""
        return envelope_of(self.body)


def envelope_of(body: bytes) -> dict[str, Any] | None:
    """The envelope a message's ``body`` carries, or None for a body that is none: bytes that are no JSON, a JSON value
    that is no object, or one nested deeper than `MAX_ENVELOPE_DEPTH` (past the parser's own bound that is a
    `RecursionError`, which is no `ValueError`).

    EVERY READER OF A MESSAGE'S BODY READS IT HERE: each lane's deliveries, and a publisher reading back what the stream
    kept under its event's id, which another publisher may have put there.
    """
    try:
        parsed = json.loads(body)
    except ValueError, RecursionError:
        return None
    return parsed if isinstance(parsed, dict) and _nests_within(parsed, MAX_ENVELOPE_DEPTH) else None


def _nests_within(value: object, levels: int) -> bool:
    """Whether ``value`` nests objects and arrays no deeper than ``levels``, walked a level at a time: a walk by
    recursion would have the bound this one enforces."""
    holders = [value] if isinstance(value, (dict, list)) else []
    for _ in range(levels):
        if not holders:
            return True
        holders = [held for holder in holders for held in (holder.values() if isinstance(holder, dict) else holder) if isinstance(held, (dict, list))]
    return not holders


def being_cancelled() -> bool:
    """Whether the task running this was asked to stop.

    A `CancelledError` raised while it was not comes from what the task awaited (a future another task cancelled), so it
    is that work's failure. Passed on, it would end the loop the task serves as a cancelled task, which a supervisor
    reads as a stop it asked for: the follow would be gone with its process still Ready.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


__all__ = [
    "MAX_ENVELOPE_DEPTH",
    "Delivery",
    "being_cancelled",
    "envelope_of",
]
