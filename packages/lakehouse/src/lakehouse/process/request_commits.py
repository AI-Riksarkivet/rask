"""Whether the running request's write has begun its commit, which decides how its deadline answers it (ADR 0203).

Past the deadline, a request whose commit had begun is answered as one that may have applied (500). Any other is answered
503, and a commit it would begin later is refused, so the 503 stays true. This covers only writes that call
`commit_begins`: neither a Lance commit nor an OpenFGA write does.

A task started from a request copies the request's mark, and its later commits would be refused. So a long-lived task is
started by the process.
"""

import threading
from contextvars import ContextVar
from typing import Final


class LateCommitRefusedError(RuntimeError):
    """A write's commit refused because its request was already answered at its deadline, with no commit begun."""


class CommitMark:
    """One request's commit: whether a write of it has begun one, and whether its caller was answered with none begun."""

    def __init__(self) -> None:
        # A door may report from a worker thread, while the deadline settles on the event loop.
        self._lock = threading.Lock()
        self._begun = False
        self._closed = False

    @property
    def begun(self) -> bool:
        """Whether a write of this request has begun its commit."""
        with self._lock:
            return self._begun

    def begin(self) -> None:
        """Record that a write of this request begins its commit.

        Raises:
            LateCommitRefusedError: The request was answered at its deadline before this commit began.
        """
        with self._lock:
            if self._closed:
                raise LateCommitRefusedError(
                    "the request was answered at its deadline before this commit began, so the commit is refused and the write rolls back"
                )
            self._begun = True

    def settle(self) -> bool:
        """Whether a write of this request had begun its commit; if none had, every later one is refused."""
        with self._lock:
            if not self._begun:
                self._closed = True
            return self._begun


#: The running request's mark; `None` outside a request with a deadline.
_MARK: Final[ContextVar[CommitMark | None]] = ContextVar("request_commit_mark", default=None)


def marking(mark: CommitMark) -> None:
    """Give the running context `mark`, to which every write in it reports its commit."""
    _MARK.set(mark)


def commit_begins() -> None:
    """Report that a write of the running request begins its commit; without a mark, do nothing.

    Raises:
        LateCommitRefusedError: The request was answered at its deadline before this commit began.
    """
    if (mark := _MARK.get()) is not None:
        mark.begin()


__all__ = ["CommitMark", "LateCommitRefusedError", "commit_begins", "marking"]
