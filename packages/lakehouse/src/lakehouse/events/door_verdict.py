"""What a bus door does with an event once its signature has been checked.

A refusal is final: the door acknowledges the event and it is gone. An unreadable key list says nothing about the
signature, so the event is delivered again. An exception that is neither propagates, since refusing on the door's own bug
would throw a good event away.
"""

from collections.abc import Callable
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from lakehouse.events.signing import KeySourceUnavailableError, RefusalReason, SignatureError, VerifiedSignature


#: What OBSERVE reports when it could not read the keys a signature is checked against.
KEYS_UNAVAILABLE: Final = "keys_unavailable"
#: What OBSERVE reports it would have done. A closed set, so a counter may be labelled with it.
type Observed = RefusalReason | Literal["keys_unavailable"]


class DoorMode(StrEnum):
    """How a door treats an event's signature (the chart's `signing.doors`).

    OFF verifies nothing. OBSERVE verifies, always acts, and reports what ENFORCE would have done; run it until every
    producer signs, because ENFORCE destroys an unsigned event. ENFORCE acts only on a verified event.
    """

    OFF = "off"
    OBSERVE = "observe"
    ENFORCE = "enforce"


class DoorVerdict(BaseModel):
    """What the door does with the event, and what it reports.

    Attributes:
        act: Whether the door does what the event asks for.
        retry: Whether to have the event delivered again. Set only when ENFORCE could not read the keys.
        refused: Why ENFORCE refused the event.
        observed: Why OBSERVE would not have acted; `None` when the signature verified.
        verified: What the check established. A door that admits something on the signer's identity reads it here, never
            from the event.
        detail: The check's own sentence for a refusal or an outage. It quotes the event, so bound it before logging it or
            answering with it.
    """

    model_config = ConfigDict(frozen=True)

    act: bool
    retry: bool = False
    refused: RefusalReason | None = None
    observed: Observed | None = None
    verified: VerifiedSignature | None = None
    detail: str | None = None


def judge(verify: Callable[[], VerifiedSignature], mode: DoorMode) -> DoorVerdict:
    """The verdict for one event, whose signature check is `verify`. OFF never calls it.

    Blocks while `verify` reads keys, so an async door runs it in a thread.
    """
    if mode is DoorMode.OFF:
        return DoorVerdict(act=True)
    observing = mode is DoorMode.OBSERVE
    try:
        verified = verify()
    except SignatureError as exc:
        return DoorVerdict(act=True, observed=exc.reason, detail=str(exc)) if observing else DoorVerdict(act=False, refused=exc.reason, detail=str(exc))
    except KeySourceUnavailableError as exc:
        return DoorVerdict(act=True, observed=KEYS_UNAVAILABLE, detail=str(exc)) if observing else DoorVerdict(act=False, retry=True, detail=str(exc))
    return DoorVerdict(act=True, verified=verified)


__all__ = [
    "KEYS_UNAVAILABLE",
    "DoorMode",
    "DoorVerdict",
    "Observed",
    "judge",
]
