"""How long a request has to finish a step it marked before the catalog takes the step over."""

from datetime import timedelta
from typing import Final

from lance_namespace import ConcurrentModificationError, InternalError, LanceNamespaceError, ServiceUnavailableError


__all__ = ["LEASE", "ChangeLanded", "LeftToTheCatalogError", "raise_as_landed"]

#: Long enough that a slow request, whose steps are milliseconds apart, is not overtaken. Compare it on the database's
#: clock, which the replicas share.
LEASE: Final = timedelta(minutes=15)


class ChangeLanded:
    """Marks an error a door raises after its change committed, so the change stands and the catalog completes it.

    An idempotency key stays claimed on such an error: a resend run as a new request would act on the object the first
    attempt already changed.
    """


class LeftToTheCatalogError(ChangeLanded, ConcurrentModificationError):
    """The request marked its change and stopped before the next step. The catalog completes the change."""


def raise_as_landed(change: str, exc: Exception) -> None:
    """Raise `exc`, which stopped a door after `change` landed, as a change left to the catalog.

    This is for an error whose type says that nothing changed. Passed on as it is, it would make the door withdraw its
    announcement and free the idempotency key. For any other error this returns, and the caller raises it.

    Raises:
        LeftToTheCatalogError: `exc` says that nothing changed.
    """
    if isinstance(exc, LanceNamespaceError) and not isinstance(exc, ServiceUnavailableError | InternalError | ChangeLanded):
        raise LeftToTheCatalogError(f"{change} is marked and the catalog completes it: {exc}") from exc
