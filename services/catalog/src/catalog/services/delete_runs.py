"""The lease that lets one attempt at a time delete a project or a warehouse.

The object's row names the attempt and when it last renewed. An attempt must renew before each step that changes another
store, and act only while the row still names it, so that one taken over changes nothing more. One that fails gives the
delete back at once, so that a retry need not wait for the lease to run out.
"""

from datetime import datetime, timedelta
from typing import Final
from uuid import uuid4

from sqlalchemy import ColumnElement, func, or_
from sqlalchemy.orm import Mapped


#: How long after its last renewal an attempt may be taken over. It must be longer than any single step.
LEASE: Final[timedelta] = timedelta(minutes=15)


def new_attempt() -> str:
    """A token naming one attempt at a delete."""
    return uuid4().hex


def free_for_another(attempt: Mapped[str | None], since: Mapped[datetime | None]) -> ColumnElement[bool]:
    """Whether no attempt runs a row's delete, or the one that does is past the lease on the database's clock."""
    return or_(attempt.is_(None), since <= func.clock_timestamp() - LEASE)
