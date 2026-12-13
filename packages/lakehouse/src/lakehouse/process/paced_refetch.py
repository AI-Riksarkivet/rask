"""A fetch on a request path that a caller's own text asks for, admitted at a pace and shared by whoever meets it.

A verifier holds a source's keys and fetches them again when a caller names one it does not hold: a token's ``kid``
(`lakehouse.governed.oidc`), a signed event's key id (`lakehouse.events.published_keys`). That name is the caller's
unverified text, so without a pace every request naming a novel one buys a live fetch, each free to hold a worker for the
fetch's timeout ([[LH-431]], ADR 0203). :class:`PacedRefetch` admits one fetch per interval: counted from when a fetch
BEGAN, claimed under its lock before the fetch runs, outside it, so a fetch that fails counts like one that succeeds, since
a source that does not answer is when another attempt costs most. A request that meets a fetch in flight joins it: it
starts none, and waits for that one to end, for at most the wait its turn names, so a key the source rotated in is found
by every request of the burst that carried it. A request that meets no fetch in flight inside the interval fetches
nothing and is judged on what is held.

Verification runs in worker threads (a governed door's authentication is a sync dependency, an event's verification a
blocking read), so the wait is a ``threading.Event``, never an event loop's.
"""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager

from pydantic import BaseModel, ConfigDict, SkipValidation


__all__ = ["Flight", "PacedRefetch", "Turn"]


class Flight[T]:
    """A fetch in flight: ended once its request leaves the fetch. ``landed`` is what it installed, which its own request
    and every request that joined it are judged on; ``failure`` says why it failed."""

    def __init__(self) -> None:
        self._ended = threading.Event()
        self.landed: T | None = None
        self.failure: str | None = None

    def end(self, failure: str | None) -> None:
        self.failure = failure
        self._ended.set()

    def wait(self, timeout: float) -> bool:
        """Whether the fetch ended within ``timeout`` seconds; ``landed`` and ``failure`` are read only after it has."""
        return self._ended.wait(timeout)


class Turn[T](BaseModel):
    """What :meth:`PacedRefetch.turn` gives a request."""

    # `arbitrary_types_allowed` for `flight`: a `Flight` is a live collaborator, kept as the very object others join.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    #: This request fetches; the pace's interval starts now.
    fetches: bool
    #: The flight this request runs, or joined and saw end: the request records, or reads, what it installed.
    flight: SkipValidation[Flight[T] | None] = None
    #: Why the fetch this request joined failed, as its own request's failure was named.
    failed: str | None = None
    #: The fetch this request joined outlasted the wait its turn named.
    waited_out: bool = False


class PacedRefetch[T]:
    """Admits one fetch per ``interval_seconds`` of ``clock``, and lets a request that meets it in flight join it.

    ``failure_of`` names a fetch that raised, for every request that joined it: they never met the exception, and all they
    know is that what they waited for did not arrive.
    """

    def __init__(self, *, interval_seconds: float, clock: Callable[[], float], failure_of: Callable[[BaseException], str]) -> None:
        self._interval_seconds = interval_seconds
        self._clock = clock
        self._failure_of = failure_of
        self._lock = threading.Lock()
        self._began: float | None = None
        self._flight: Flight[T] | None = None

    @contextmanager
    def turn(self, *, join_seconds: float) -> Generator[Turn[T]]:
        """This request's turn, held for the ``with`` block. A turn that fetches ends its flight when the block is left,
        failed if the block raised, and so wakes every request that joined it, each of which waited at most
        ``join_seconds`` for it."""
        fetching: Flight[T] | None = None
        with self._lock:
            joined = self._flight
            if joined is None:
                now = self._clock()
                if self._began is None or now - self._began >= self._interval_seconds:
                    self._began = now
                    self._flight = fetching = Flight()
        if joined is not None:
            # Outside the lock, so the fetch can end.
            if joined.wait(join_seconds):
                yield Turn[T](fetches=False, flight=joined, failed=joined.failure)
            else:
                yield Turn[T](fetches=False, waited_out=True)
            return
        if fetching is None:
            yield Turn[T](fetches=False)
            return
        failure: str | None = None
        try:
            yield Turn[T](fetches=True, flight=fetching)
        except BaseException as exc:
            failure = self._failure_of(exc)
            raise
        finally:
            with self._lock:
                self._flight = None
            fetching.end(failure)
