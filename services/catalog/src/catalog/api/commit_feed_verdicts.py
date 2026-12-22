"""One replica's memory of its verdicts on the commit feed's messages, so that followers do not have each one judged again.

A verdict is kept under the SHA-256 of the whole message. An event id would not do: a signature copied onto other data has
to be checked against that data. An admission is kept only as long as the list of keys it was checked against is trusted,
so a withdrawn key does not go on admitting what it signed.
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
    """The verdict on one event's signature, and how long an admission holds; `None` where no list of keys was read."""

    model_config = ConfigDict(frozen=True)

    verdict: DoorVerdict
    believed_until: float | None


class SignatureRule(BaseModel):
    """The rule an event's signature is judged under: the mode, and the accounts that may sign or delegate signing."""

    model_config = ConfigDict(frozen=True)

    mode: DoorMode
    signers: frozenset[str]
    delegators: frozenset[str]


def judge_signature(arrived: Mapping[str, Any], *, keys: PublishedKeys, rule: SignatureRule) -> Judgement:
    """Judge the signature of an OpenLineage event, given as it was published. Blocks: it may read keys from the store."""
    if rule.mode is DoorMode.OFF:
        return Judgement(verdict=DoorVerdict(act=True), believed_until=None)
    claim = signature_of(arrived)
    source = keys.for_event(claim.kid if claim else None)
    verdict = judge_door(lambda: verify_signature(arrived, source=source, signers=rule.signers, delegators=rule.delegators), rule.mode)
    return Judgement(verdict=verdict, believed_until=source.believed_until)


class _Kept(BaseModel):
    model_config = ConfigDict(frozen=True)

    verdict: Verdict
    #: When it expires, on the clock of `Verdicts`; `None` for never.
    until: float | None


def _believed_until(_key: bytes, kept: _Kept, _now: float) -> float:
    return math.inf if kept.until is None else kept.until


class Verdicts:
    """At most `kept` verdicts, the least recently read going first. Safe to use from several threads.

    `clock` must be the clock the key reader uses, since the end of an admission is a time on it.
    """

    def __init__(self, kept: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._kept: TLRUCache[bytes, _Kept] = TLRUCache(maxsize=kept, ttu=_believed_until, timer=clock)
        self._lock = threading.Lock()

    @staticmethod
    def key_of(body: bytes) -> bytes:
        """The key for a message, from its body as the stream stored it."""
        return hashlib.sha256(body).digest()

    def kept(self, key: bytes) -> Verdict | None:
        """The verdict kept under `key`, or `None` where there is none or it has expired."""
        with self._lock:
            held = self._kept.get(key)
        return None if held is None else held.verdict

    def keep(self, key: bytes, verdict: Literal["unparseable", "refused"]) -> bool:
        """Keep a verdict that does not expire. Return whether it is the first under `key`, so a caller counts it once.

        Do not keep a message whose signer's keys could not be read: it has to be judged again.
        """
        return self._put(key, _Kept(verdict=verdict, until=None))

    def admit(self, key: bytes, judgement: Judgement) -> None:
        """Keep an admission until its list of keys expires, or for `KEY_TTL_SECONDS` where no list was read."""
        until = judgement.believed_until if judgement.believed_until is not None else self._clock() + KEY_TTL_SECONDS
        self._put(key, _Kept(verdict="admitted", until=until))

    def _put(self, key: bytes, kept: _Kept) -> bool:
        with self._lock:
            first = key not in self._kept
            self._kept[key] = kept
        return first


__all__ = ["Judgement", "SignatureRule", "Verdict", "Verdicts", "judge_signature"]
