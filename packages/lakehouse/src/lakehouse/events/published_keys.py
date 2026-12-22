"""The public keys each signing identity publishes, read through an injected fetch and cached for a short time.

A list that cannot be read and a list that does not exist give one answer, `KeySourceUnavailableError`. Neither says
anything about a signature, and refusing on it would destroy honest events.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict

from lakehouse.events.signing import KeySourceUnavailableError, parse_published_keys
from lakehouse.process.paced_refetch import PacedRefetch


#: The field of an identity's published secret that lists its keys.
_KEYS_FIELD: Final = "keys"

#: How long a list is served without reading it again, and so how long a key removed from it goes on verifying.
KEY_TTL_SECONDS: Final = 60.0

#: The least time between two reads forced by unknown key ids, counted from when the last one began, failed ones
#: included. A stream of forged ids costs one read per interval.
KEY_REFRESH_INTERVAL_SECONDS: Final = 30.0

#: How many unknown key ids are remembered per identity. Anyone can make them up, so the memory is bounded, and one
#: identity's flood does not push out another's. An event is decided when it is delivered again, 120 s later, so this must
#: hold the ids of two such intervals: about 34 new ids a second. An id pushed out costs its event one more delivery.
MAX_UNKNOWN_KEY_IDS: Final = 8192


class _Read(BaseModel):
    """One read of an identity's published list."""

    model_config = ConfigDict(frozen=True)

    keys: tuple[str, ...]
    #: When the read began. A list read before a key id was first met may predate that key.
    started: float
    #: When the read ended, from which the TTL is counted.
    finished: float


class PublishedKeys:
    """What each signer publishes, read through `fetch` and cached.

    `fetch(identity)` returns the fields of the identity's published secret, or an empty mapping when it could not be
    read. It blocks, so an async door verifies in a thread.

    Reads of one identity run one at a time. A failed read also answers the verifications that were waiting behind it, so
    a store that hangs costs one timeout and not one each. Ask only for configured identities: the cache is keyed by them.
    """

    def __init__(self, fetch: Callable[[str], Mapping[str, str]], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        # Everything below is per identity, and `_failed`, `_sightings` and `_paces` are touched only under its lock.
        self._reads: dict[str, _Read] = {}
        #: When the latest read ended in failure; cleared by a read that succeeds.
        self._failed: dict[str, float] = {}
        #: The unknown key ids and when each was first met, the least recently met first.
        self._sightings: dict[str, OrderedDict[str, float]] = {}
        #: The pace of the reads that unknown key ids force.
        self._paces: dict[str, PacedRefetch[_Read]] = {}
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def for_event(self, kid: str | None) -> KeysForOneEvent:
        """The key source for one verification, which begins now, of an event that names the key id `kid`."""
        return KeysForOneEvent(self, arrived=self._clock(), kid=kid)

    def cached(self, identity: str, *, arrived: float) -> _Read:
        """The identity's list, read again once it is older than the TTL.

        Raises:
            KeySourceUnavailableError: The list could not be read, or a read failed since `arrived`, when the
                verification began.
        """
        with self._lock_for(identity):
            held = self._reads.get(identity)
            if held is not None and self._clock() - held.finished < KEY_TTL_SECONDS:
                return held
            return self._read(identity, arrived=arrived)

    def read_for_unknown_key_id(self, identity: str, kid: str | None, *, arrived: float) -> _Read:
        """The identity's list, from a read that began after `kid` was first met.

        A key is published before it signs anything, so such a list holds the key unless it has been withdrawn. First met
        counts from the event's first delivery, or every delivery would wait for yet another read.

        Raises:
            KeySourceUnavailableError: The list could not be read, or another read is not due yet. Judge the event again
                later.
        """
        with self._lock_for(identity):
            first_met = self._record_sighting(identity, kid, arrived)
            held = self._reads.get(identity)
            if held is not None and held.started >= first_met:
                return held
            # The identity's lock is held, so there is never a read in flight to wait for.
            with self._pace_for(identity).turn(join_seconds=0.0) as turn:
                if turn.fetches:
                    return self._read(identity, arrived=arrived)
            raise KeySourceUnavailableError(
                f"no read of the public keys {identity!r} publishes has begun since this key id was first met, "
                "and the last one an unknown key id forced began moments ago; retry after the interval"
            )

    def _record_sighting(self, identity: str, kid: str | None, arrived: float) -> float:
        """Remember that `kid` was met, and return when it was first met."""
        if kid is None:
            return arrived
        met = self._sightings.get(identity)
        if met is None:
            met = self._sightings[identity] = OrderedDict[str, float]()
        first = min(met.get(kid, arrived), arrived)
        met[kid] = first
        met.move_to_end(kid)
        if len(met) > MAX_UNKNOWN_KEY_IDS:
            met.popitem(last=False)
        return first

    def _pace_for(self, identity: str) -> PacedRefetch[_Read]:
        pace = self._paces.get(identity)
        if pace is None:
            pace = self._paces[identity] = PacedRefetch[_Read](interval_seconds=KEY_REFRESH_INTERVAL_SECONDS, clock=self._clock, failure_of=str)
        return pace

    def _lock_for(self, identity: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(identity)
            if lock is None:
                lock = self._locks[identity] = threading.Lock()
            return lock

    def _read(self, identity: str, *, arrived: float) -> _Read:
        """Read the list, unless a read has failed since `arrived`. Call with the identity's lock held."""
        failed = self._failed.get(identity)
        if failed is not None and failed >= arrived:
            raise KeySourceUnavailableError(f"the public keys {identity!r} publishes could not be read by the read this verification waited for")
        started = self._clock()
        bundle = self._fetch(identity)
        keys = tuple(parse_published_keys(bundle.get(_KEYS_FIELD, "")))
        if not keys:
            self._failed[identity] = self._clock()
            raise KeySourceUnavailableError(f"the public keys {identity!r} publishes could not be read")
        read = _Read(keys=keys, started=started, finished=self._clock())
        self._reads[identity] = read
        self._failed.pop(identity, None)
        return read


class KeysForOneEvent:
    """The `PublicKeySource` of one verification."""

    def __init__(self, keys: PublishedKeys, *, arrived: float, kid: str | None) -> None:
        self._keys = keys
        self._arrived = arrived
        self._kid = kid
        self._oldest_read: float | None = None

    def published(self, identity: str) -> Sequence[str]:
        """The identity's keys, which may come from the cache."""
        return self._answered(self._keys.cached(identity, arrived=self._arrived))

    def refresh(self, identity: str) -> Sequence[str]:
        """The identity's keys, from a read that began after the event's key id was first met."""
        return self._answered(self._keys.read_for_unknown_key_id(identity, self._kid, arrived=self._arrived))

    @property
    def believed_until(self) -> float | None:
        """When a verdict reached on these keys expires, on the reader's clock; `None` before any were read."""
        return None if self._oldest_read is None else self._oldest_read + KEY_TTL_SECONDS

    def _answered(self, read: _Read) -> Sequence[str]:
        self._oldest_read = read.finished if self._oldest_read is None else min(self._oldest_read, read.finished)
        return read.keys


__all__ = [
    "KEY_REFRESH_INTERVAL_SECONDS",
    "KEY_TTL_SECONDS",
    "MAX_UNKNOWN_KEY_IDS",
    "KeysForOneEvent",
    "PublishedKeys",
]
