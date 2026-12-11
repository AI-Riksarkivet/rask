"""How long the catalog gives a request that owes a step before it takes the step over itself."""

from datetime import timedelta
from typing import Final

from lance_namespace import ConcurrentModificationError


__all__ = ["LEASE", "ChangeLanded", "LeftToTheCatalogError"]

#: How long a request that marked a step (a table's change of name, a drop, a hidden branch, a filed announcement) is
#: given to finish it. A request takes its steps one backend call apart, milliseconds in practice; the lease is minutes
#: so that a slow request is never overtaken, and short enough that a stopped one is settled the same day. Judged on the
#: database's clock, the one clock every replica shares.
LEASE: Final = timedelta(minutes=15)


class ChangeLanded:
    """Mixed into a refusal a door raises after its change committed: the request answers an error, and the change stands
    for the catalog to complete. An idempotency key's claim is not given back on such a refusal, since a resend run as a
    new request would act on an object the first attempt already changed; its lease ends instead, so the resend judges
    what the first attempt left (`catalog.api.idempotency.Converge.ended`)."""


class LeftToTheCatalogError(ChangeLanded, ConcurrentModificationError):
    """A door's change is marked and the request stopped short of its next step (409, code 14): the catalog takes the step
    over once the request's lease has passed."""
