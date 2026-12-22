"""A fetch that a caller's unverified text asks for on a request path, admitted at a pace and shared by whoever meets it.

Without a pace, each request naming a made-up key id would buy a live fetch and hold a worker for its timeout (ADR 0203).
It is for code that runs in worker threads: a request that joins a fetch blocks its thread.
"""

import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager

from pydantic import BaseModel, ConfigDict, SkipValidation


__all__ = ["Flight", "PacedRefetch", "Turn"]


class Flight[T]:
    """A fetch in flight.

    `landed` is what it installed, which the request that fetched records and every request that joined is judged on;
    `failure` says why it failed.
    """

    def __init__(self) -> None:
        self._ended = threading.Event()
        self.landed: T | None = None
        self.failure: str | None = None

    def end(self, failure: str | None) -> None:
        """End the fetch and wake every request that joined it."""
        self.failure = failure
        self._ended.set()

    def wait(self, timeout: float) -> bool:
        """Whether the fetch ended within `timeout` seconds. Read `landed` and `failure` only after it has."""
        return self._ended.wait(timeout)


class Turn[T](BaseModel):
    """What `PacedRefetch.turn` gives a request. With every field at its default, it judges on what is already held."""

    # `arbitrary_types_allowed` for `flight`, which must stay the very object others join.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    #: This request must fetch, and set `flight.landed`.
    fetches: bool
    #: The flight this request runs, or joined and saw end.
    flight: SkipValidation[Flight[T] | None] = None
    #: Why the fetch this request joined failed.
    failed: str | None = None
    #: The fetch this request joined outlasted its wait.
    waited_out: bool = False


class PacedRefetch[T]:
    """Admits one fetch per `interval_seconds` of `clock`, and lets a request that meets it in flight join it.

    The interval counts from when a fetch began, whether or not it succeeded. `failure_of` puts a fetch's exception into
    words for the requests that joined it.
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
        """This request's turn, held for the `with` block, having waited at most `join_seconds` for a fetch in flight.

        A turn that fetches ends its flight when the block is left, as failed if the block raised.
        """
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
