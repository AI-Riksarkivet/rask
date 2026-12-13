"""What one replica has judged of the commit topic's messages, so each is parsed and its signature checked once a replica.

Every follower of the commit feed reads the same messages (ADR 0231), so without a memory each page judges them again:
measured 2026-12-01 offline, signature checks were 124 ms of a page of 500, and keeping each verdict took a page from
577 ms to 431 ms. A verdict is kept under the SHA-256 of the message's body as the stream stored it, every byte of it,
so it is reused only for the message it was given on: an event id names nobody, and a signature copied onto other data
must be checked on that data.

What is kept, and for how long:

- a message that is no announcement is kept as such, and so is one whose signature the doors' rule refused: an
  enforcing door's refusal is final (`lakehouse.events.door_verdict`), so each is counted once a replica, on the verdict
  that made it, not once a follower's read;
- an admitted message is kept until the key list it was verified against stops being believed: the end of that list's
  read plus `lakehouse.events.published_keys.KEY_TTL_SECONDS`, the moment the key reader itself would read the list
  again (`KeysForOneEvent.believed_until`), never later. A key withdrawn from the list therefore stops serving what it
  signed when it stops verifying anything new: within one TTL of the read that last listed it, the bound the reader
  alone keeps;
- a message whose signers' keys could not be read is not kept: it is judged again on the next read, once they can be.

Bounded at the setting's count (`LANCE_COMMIT_FEED_VERDICTS_KEPT`), the least recently read going first. Read and
written from the worker thread that judges a page, so behind a lock. The verdicts and the key reader keep one clock (the
monotonic clock, or the one a test gives both).
"""

import hashlib
import math
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

from cachetools import TLRUCache
from pydantic import BaseModel, ConfigDict

from lakehouse.events.door_verdict import DoorMode, DoorVerdict
from lakehouse.events.door_verdict import judge as judge_door
from lakehouse.events.published_keys import KEY_TTL_SECONDS, PublishedKeys
from lakehouse.events.signing import signature_of, verify_signature


type Verdict = Literal["unparseable", "refused", "admitted"]


class Judgement(BaseModel):
    """The signature doors' verdict on one event, and until when an admission is believed (``None``: no key list was
    read for it, as with the doors off or a refusal from the event alone)."""

    model_config = ConfigDict(frozen=True)

    verdict: DoorVerdict
    believed_until: float | None


class SignatureRule(BaseModel):
    """The rule an event's signature is judged under: the doors' mode, and the signers and delegators the estate lists."""

    model_config = ConfigDict(frozen=True)

    mode: DoorMode
    signers: frozenset[str]
    delegators: frozenset[str]


def judge_signature(arrived: Mapping[str, Any], *, keys: PublishedKeys, rule: SignatureRule) -> Judgement:
    """The verdict on the OpenLineage event ``arrived``, judged over its data exactly as published against ``keys``, and
    the moment the key list it was judged on stops being believed. Blocking (a key read is a store read)."""
    if rule.mode is DoorMode.OFF:
        return Judgement(verdict=DoorVerdict(act=True), believed_until=None)
    claim = signature_of(arrived)
    source = keys.for_event(claim.kid if claim else None)
    verdict = judge_door(lambda: verify_signature(arrived, source=source, signers=rule.signers, delegators=rule.delegators), rule.mode)
    return Judgement(verdict=verdict, believed_until=source.believed_until)


class _Kept(BaseModel):
    model_config = ConfigDict(frozen=True)

    verdict: Verdict
    #: When an admission stops being believed, on the verdicts' clock; ``None`` for a verdict kept until evicted.
    until: float | None


def _believed_until(_key: bytes, kept: _Kept, _now: float) -> float:
    """Until when ``kept`` is served: an admission until its key list stops being believed, any other verdict until it
    is evicted."""
    return math.inf if kept.until is None else kept.until


class Verdicts:
    """The verdicts one replica keeps, at most ``kept`` of them: a time-aware LRU (`cachetools.TLRUCache`), whose own
    clock is the verdicts' and which is not thread-safe, so it is used behind the lock."""

    def __init__(self, kept: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._kept: TLRUCache[bytes, _Kept] = TLRUCache(maxsize=kept, ttu=_believed_until, timer=clock)
        self._lock = threading.Lock()

    @staticmethod
    def key_of(body: bytes) -> bytes:
        """The key a message's verdict is kept under: the SHA-256 of its body as stored."""
        return hashlib.sha256(body).digest()

    def kept(self, key: bytes) -> Verdict | None:
        """The verdict kept under ``key``, or ``None`` when none is, or an admission's key list is no longer believed."""
        with self._lock:
            held = self._kept.get(key)
        return None if held is None else held.verdict

    def keep(self, key: bytes, verdict: Literal["unparseable", "refused"]) -> bool:
        """Keep a verdict that holds until it is evicted, letting the least recently read go past the bound; whether no
        verdict was kept under ``key``, so a verdict two pages reached at once is counted by one."""
        return self._put(key, _Kept(verdict=verdict, until=None))

    def admit(self, key: bytes, judgement: Judgement) -> None:
        """Keep the admission ``judgement`` made until the key list it was judged on stops being believed
        (``judgement.believed_until``). One judged on no key list (the doors off, or observing doors that read none)
        is believed for `KEY_TTL_SECONDS` from now, as long as any list would be."""
        until = judgement.believed_until if judgement.believed_until is not None else self._clock() + KEY_TTL_SECONDS
        self._put(key, _Kept(verdict="admitted", until=until))

    def _put(self, key: bytes, kept: _Kept) -> bool:
        with self._lock:
            first = key not in self._kept
            self._kept[key] = kept
        return first


__all__ = ["Judgement", "SignatureRule", "Verdict", "Verdicts", "judge_signature"]
