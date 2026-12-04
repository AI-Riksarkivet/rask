"""A project's or a warehouse's delete runs alone (ADR 0230 §1).

Its delete marks the object's row with the attempt that runs it and since when, and the mark lands only while no other
attempt runs it or the one that does is past :data:`LEASE` on the database's clock: a second delete meanwhile is told to
retry, and the next delete after a request died mid-way takes its attempt over. Before every step that changes another
store the attempt asks whether it still runs the delete and renews its lease where it does, and the end acts only on a row
its attempt still holds, so an attempt taken over changes nothing more. An attempt that fails hands its delete back at
once, so its re-issue need not wait out the lease.

A connection-held lock for the delete's whole run is not used: it would hold a connection across Lance, the store and
OpenFGA for the whole cascade, and a lost connection frees it with no record of what was done.
"""

from datetime import datetime, timedelta
from typing import Final
from uuid import uuid4

from sqlalchemy import ColumnElement, func, or_
from sqlalchemy.orm import Mapped


#: How long an attempt keeps a delete it last renewed before another may take it over. Each step renews it, so only an
#: attempt whose request died, or one stuck in a single step this long, is taken over.
LEASE: Final[timedelta] = timedelta(minutes=15)


def new_attempt() -> str:
    """A token naming one attempt at a delete."""
    return uuid4().hex


def free_for_another(attempt: Mapped[str | None], since: Mapped[datetime | None]) -> ColumnElement[bool]:
    """Whether a row's delete is run by no attempt, or by one past the lease."""
    return or_(attempt.is_(None), since <= func.clock_timestamp() - LEASE)
