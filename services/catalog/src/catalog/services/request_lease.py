"""How long the catalog gives a request that owes a step before it takes the step over itself."""

from datetime import timedelta
from typing import Final


__all__ = ["LEASE"]

#: How long a request that marked a step (a table's change of name, a drop, a hidden branch, a filed announcement) is
#: given to finish it. A request takes its steps one backend call apart, milliseconds in practice; the lease is minutes
#: so that a slow request is never overtaken, and short enough that a stopped one is settled the same day. Judged on the
#: database's clock, the one clock every replica shares.
LEASE: Final = timedelta(minutes=15)
