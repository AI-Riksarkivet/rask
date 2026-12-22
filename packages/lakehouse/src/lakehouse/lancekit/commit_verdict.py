"""What a failed Lance commit means, and above all whether it is safe to send again.

pylance raises a typed `CommitConflictError` on some paths and a bare `OSError` or `ValueError` on the others (13.0.0), so
the message is matched where there is no type.
"""

from enum import Enum
from typing import Final

from lance.commit import CommitConflictError


__all__ = ["CommitVerdict", "classify_commit_failure", "is_retryable_conflict"]


class CommitVerdict(Enum):
    """What a failed commit means."""

    #: The version the commit builds on does not exist: the table was only declared, or the version was cleaned up. The
    #: caller's error, since sending it again fails for ever.
    NO_BASE = "no_base"
    #: The data does not fit the table, such as another schema or file version.
    CLIENT_ERROR = "client_error"
    #: The table changed under the writer in a way the commit cannot be applied to. Sending it again corrupts the table.
    INCOMPATIBLE = "incompatible"
    #: Another commit came first. Read the table again and commit again.
    RETRYABLE_CONFLICT = "retryable_conflict"
    #: The commit may have landed. Look at the table before sending it again, or it may apply twice.
    OUTCOME_UNKNOWN = "outcome_unknown"
    #: Anything else, taken as the store's failure and not the request's.
    STORE_UNAVAILABLE = "store_unavailable"


_NO_BASE = ("must already exist unless", "manifest was not found", "no such file")
_CLIENT_ERROR = (
    "different schema",
    "fields did not match",
    "same version",
    "invalid input",
    # These two read "Invalid user input", which the phrase above does not match (pylance 12.0.0).
    "mixes v1 and v2 data files",
    "unknown lance storage version",
)
_INCOMPATIBLE = ("incompatible transaction",)
_OUTCOME_UNKNOWN = ("is unknown: the commit may or may not have been applied",)
_CONFLICT = ("commit conflict", "concurrent")


#: Lance's own phrase for a retryable conflict. A looser word such as "concurrent" could be a column's name.
_LANCE_RETRYABLE_CONFLICT: Final = "retryable commit conflict"


def is_retryable_conflict(exc: BaseException) -> bool:
    """Whether Lance itself calls `exc` a retryable commit conflict, by its type or in its message."""
    if isinstance(exc, CommitConflictError):
        return exc.retryable
    return _LANCE_RETRYABLE_CONFLICT in str(exc).lower()


def classify_commit_failure(exc: BaseException) -> CommitVerdict:
    """What this commit failure means. An unknown message is `STORE_UNAVAILABLE`."""
    if isinstance(exc, CommitConflictError):
        return CommitVerdict.RETRYABLE_CONFLICT if exc.retryable else CommitVerdict.INCOMPATIBLE
    message = str(exc).lower()
    # The order matters: a message of unknown outcome also names a conflict, and an incompatible one says "concurrent".
    for markers, verdict in (
        (_OUTCOME_UNKNOWN, CommitVerdict.OUTCOME_UNKNOWN),
        (_NO_BASE, CommitVerdict.NO_BASE),
        (_CLIENT_ERROR, CommitVerdict.CLIENT_ERROR),
        (_INCOMPATIBLE, CommitVerdict.INCOMPATIBLE),
        (_CONFLICT, CommitVerdict.RETRYABLE_CONFLICT),
    ):
        if any(m in message for m in markers):
            return verdict
    return CommitVerdict.STORE_UNAVAILABLE
