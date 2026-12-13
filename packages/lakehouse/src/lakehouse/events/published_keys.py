"""The public keys each signing identity publishes, read through an injected fetch and served from a short-lived cache ([[LH-064]], [[XC-078]]).

A verifier needs the keys its signer publishes: the identity's published list, field `keys`, current key first. Every door
that verifies reads them the same way, so the reader is one class and only HOW a list is fetched differs between services. That
is the `fetch` callable a caller injects: a service reads from the secret store under its own login
(`lakehouse.governed.signing_key.published_key_fetch`, under the name `signing_public_secret` gives the list).

`fetch(identity)` answers the fields of the list that identity publishes, or `{}` when it could not be read. An unreadable list and an absent one
are one answer, `KeySourceUnavailableError`: either way nothing is known about a signature, and a verifier that refused on a store
blip would destroy honest events.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict

from lakehouse.events.signing import KeySourceUnavailableError, parse_published_keys
from lakehouse.process.paced_refetch import PacedRefetch


#: An identity publishes its keys as the comma-separated text of its list's `keys` field.
_KEYS_FIELD: Final = "keys"

#: How long one successful read of an identity's list is served without asking again. SHORT, because the list is
#: the trust anchor: a key removed from it stops verifying within this.
KEY_TTL_SECONDS: Final = 60.0

#: The least time between two reads forced by a key id the cached list does not hold, so a stream of forged key ids
#: costs one read per interval rather than one per event. Counted from when the last such read BEGAN, a failed one
#: included, as the OIDC verifier paces its refetch for a token's unknown `kid` (`lakehouse.process.paced_refetch`): a
#: store that does not answer is when another read costs most. A key id is judged on a list read AFTER IT WAS FIRST MET
#: (`PublishedKeys.read_for_unknown_key_id`), not after the delivery in hand arrived: a redelivery arrives later than
#: the delivery before it, so a rule keyed on the arrival is deferred again by every read another event made in the
#: interval before it. The interval therefore only paces reads. A lane is handed a delivery again only after its
#: consumer's ack wait or a delay that grows with each delivery, so when a key id comes round again a read has either
#: begun since it was first met or ended long enough ago to repeat, and the redelivery ends in a verdict.
KEY_REFRESH_INTERVAL_SECONDS: Final = 30.0

#: How many key ids ONE identity remembers having met unknown, each with when it was first met. The ids are the events'
#: own text, so the memory is bounded, and per identity so that a flood against one identity cannot push another's out.
#: An id is met twice, at its delivery and at its redelivery 120 s later, where it is decided, so the memory has to hold
#: the ids of two redelivery intervals. 8192 ids (154 bytes each, 1.27 MB per identity, measured with tracemalloc on
#: CPython 3.15.2 and 3.13.15 alike, 2026-11-25) hold a flood of about 34 DIFFERENT ids a second: measured through the
#: real reader with a constant 120 s redelivery schedule emulated, none are parked at 30 a second and 88% at 36. Honest
#: traffic adds one id per rotation, while the cached list predates the new key. An id pushed out is met afresh, which
#: costs its event one more retry cycle and never a refusal on a list that predates the key.
MAX_UNKNOWN_KEY_IDS: Final = 8192


class _Read(BaseModel):
    """One read of an identity's published list, kept as it was read."""

    model_config = ConfigDict(frozen=True)

    keys: tuple[str, ...]
    #: When the read BEGAN. An unknown key id is judged only on a read that began after the key id was first met, since
    #: a list read earlier may predate the key that signed it.
    started: float
    #: When it ended: the age the TTL is counted from.
    finished: float


class PublishedKeys:
    """What each listed signer publishes, read through the injected `fetch` and cached by what the store said.

    Reads of one identity are SINGLE-FLIGHT, each behind its own lock, and a verification shares the read in progress
    whatever it answers. A success is cached. A failure answers every verification that began before it ended, so N
    verifications queued behind a hung store cost one read of its timeout, not N in turn with a worker held by each.
    A failure is kept no longer than that: a verification that begins after it ended reads afresh, and a half-seeded
    store cannot pin a missing list for a TTL.

    The locks, the cache and the failures are keyed only by identities the caller configured: the verifier reads an identity
    only after checking it against the signer set, so they are bounded by that set. The one thing keyed by the event's
    own text, the key ids it names, is a bounded memory under each identity (`MAX_UNKNOWN_KEY_IDS`).

    `fetch` BLOCKS (a read of the secret store is a blocking HTTP call), so an async door verifies in a worker thread.
    """

    def __init__(self, fetch: Callable[[str], Mapping[str, str]], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        self._reads: dict[str, _Read] = {}
        #: Per identity, when its latest read ended in failure, cleared by a read that succeeds. Touched only with that
        #: identity's lock held.
        self._failed: dict[str, float] = {}
        #: Per identity, the key ids met unknown, least recently met first, each with when it was FIRST met. Touched
        #: only with that identity's lock held.
        self._sightings: dict[str, OrderedDict[str, float]] = {}
        #: Per identity, the pace of the reads unknown key ids force. Touched only with that identity's lock held.
        self._paces: dict[str, PacedRefetch[_Read]] = {}
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def for_event(self, kid: str | None) -> KeysForOneEvent:
        """The key source for ONE verification, stamped with the moment it began and the key id its event names.

        ``None`` is an event whose facet names no key id. The kit refuses it from the event alone and asks for no
        key, so a source made for it is never asked.
        """
        return KeysForOneEvent(self, arrived=self._clock(), kid=kid)

    def cached(self, identity: str, *, arrived: float) -> _Read:
        """The identity's list from the cache while it is younger than the TTL, else from a fresh read.

        ``arrived`` is when the verification asking began: a read that failed since then answers it (`_read`).
        """
        with self._lock_for(identity):
            held = self._reads.get(identity)
            if held is not None and self._clock() - held.finished < KEY_TTL_SECONDS:
                return held
            return self._read(identity, arrived=arrived)

    def read_for_unknown_key_id(self, identity: str, kid: str | None, *, arrived: float) -> _Read:
        """The identity's list as read AFTER ``kid`` was first met unknown for it, which is what an unknown key id is judged on.

        ``arrived`` is when THIS delivery reached the verifier. The key id's first sighting is the earliest arrival
        remembered for it, so a redelivery is judged on any read that began since the FIRST delivery, whichever event
        caused the read, and never waits for one to begin after the redelivery itself. Nothing is decided early by
        that: a key is published before it signs anything, so a read that began after an event naming the key id
        arrived lists the key unless it has since left the list, and a key that has left is refused by design.

        A read that began after the first sighting is returned as it is. A list read earlier cannot decide the key id,
        and reading again for every such event would hand a forger the store: while a read an unknown key id forced
        began less than `KEY_REFRESH_INTERVAL_SECONDS` ago, that is declined with `KeySourceUnavailableError`, on which
        the door judges the event again later, and past it the store is read afresh unless a read that failed since this
        delivery arrived answers it (`_read`). A rate limit delays a verdict and never decides one.
        """
        with self._lock_for(identity):
            first_met = self._record_sighting(identity, kid, arrived)
            held = self._reads.get(identity)
            if held is not None and held.started >= first_met:
                return held
            # The identity's reads run one at a time behind its lock, so no read is ever in flight here to join.
            with self._pace_for(identity).turn(join_seconds=0.0) as turn:
                if turn.fetches:
                    return self._read(identity, arrived=arrived)
            raise KeySourceUnavailableError(
                f"no read of the public keys {identity!r} publishes has begun since this key id was first met, "
                "and the last one an unknown key id forced began moments ago; retry after the interval"
            )

    def _record_sighting(self, identity: str, kid: str | None, arrived: float) -> float:
        """Record that ``kid`` was met unknown for ``identity`` at ``arrived``, and return when it was FIRST met.

        Called with the identity's lock held. Meeting an id again keeps its earliest moment and makes it the most
        recently met, so the id pushed out at the bound is the one met least recently. An event naming no key id has
        nothing to remember, and its first moment is its own arrival.
        """
        if kid is None:
            return arrived
        met = self._sightings.get(identity)
        if met is None:
            met = self._sightings[identity] = OrderedDict()
        first = min(met.get(kid, arrived), arrived)
        met[kid] = first
        met.move_to_end(kid)
        if len(met) > MAX_UNKNOWN_KEY_IDS:
            met.popitem(last=False)
        return first

    def _pace_for(self, identity: str) -> PacedRefetch[_Read]:
        """The pace of the reads unknown key ids force for ``identity``. Called with the identity's lock held."""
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
        """One read through the injected fetch, called with the identity's lock held. Unreadable and absent are one answer:
        either way nothing is known about the signature.

        When the latest read failed at or after ``arrived``, the moment the verification asking began, that failure is the
        verification's answer: it is the read the verification waited behind, or one that began since, and another read
        would only queue behind a store that has just failed.
        """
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
    """`PublicKeySource` for one verification: `published` may answer from the cache, `refresh` only from a read since the
    key id was first met. It remembers the oldest list it answered with, so a verdict reached on it is believed no longer
    than that list is (:attr:`believed_until`)."""

    def __init__(self, keys: PublishedKeys, *, arrived: float, kid: str | None) -> None:
        self._keys = keys
        self._arrived = arrived
        self._kid = kid
        self._oldest_read: float | None = None

    def published(self, identity: str) -> Sequence[str]:
        return self._answered(self._keys.cached(identity, arrived=self._arrived))

    def refresh(self, identity: str) -> Sequence[str]:
        return self._answered(self._keys.read_for_unknown_key_id(identity, self._kid, arrived=self._arrived))

    @property
    def believed_until(self) -> float | None:
        """When the oldest list this verification was answered with stops being believed, on the reader's clock: the end of
        its read plus `KEY_TTL_SECONDS`, the moment the reader itself would read it again. ``None`` when it answered none."""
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
