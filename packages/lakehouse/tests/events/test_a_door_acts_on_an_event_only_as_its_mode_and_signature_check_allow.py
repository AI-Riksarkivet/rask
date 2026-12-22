"""A door acts on a bus event only as its mode (off, observe or enforce) and its signature check allow.

An enforcing door that acts on a refused event admits a forgery. An observing door that refuses one loses it, because a
refused event is acknowledged and not delivered again.
"""

from collections.abc import Callable
from typing import NoReturn

import pytest

from lakehouse.events.door_verdict import KEYS_UNAVAILABLE, DoorMode, DoorVerdict, judge
from lakehouse.events.signing import KeySourceUnavailableError, SignatureRefusedError, VerifiedSignature


def _verifies() -> VerifiedSignature:
    return VerifiedSignature(identity="service-catalog", kid="0123456789abcdef")


def _is_refused() -> NoReturn:
    raise SignatureRefusedError("'service-trainer' is not an identity that may sign", "signer")


def _cannot_read_the_keys() -> NoReturn:
    raise KeySourceUnavailableError("the public keys 'service-catalog' publishes could not be read")


def _fails_on_its_own() -> NoReturn:
    raise KeyError("a fault in the door, not in the event")


@pytest.mark.parametrize(
    ("mode", "check", "expected", "checks_run"),
    [
        pytest.param(DoorMode.OFF, _is_refused, DoorVerdict(act=True), 0, id="off-acts-and-never-runs-the-check"),
        pytest.param(DoorMode.ENFORCE, _fails_on_its_own, KeyError, 1, id="enforce-lets-a-doors-own-fault-propagate"),
        pytest.param(DoorMode.OBSERVE, _verifies, DoorVerdict(act=True, verified=_verifies()), 1, id="observe-acts-on-a-verified-event-and-reports-nothing"),
        pytest.param(
            DoorMode.OBSERVE,
            _cannot_read_the_keys,
            DoorVerdict(act=True, observed=KEYS_UNAVAILABLE, detail="the public keys 'service-catalog' publishes could not be read"),
            1,
            id="observe-acts-and-reports-that-the-keys-were-unreadable",
        ),
        pytest.param(
            DoorMode.OBSERVE,
            _is_refused,
            DoorVerdict(act=True, observed="signer", detail="'service-trainer' is not an identity that may sign"),
            1,
            id="observe-acts-and-reports-why-enforce-would-refuse",
        ),
        pytest.param(DoorMode.ENFORCE, _verifies, DoorVerdict(act=True, verified=_verifies()), 1, id="enforce-acts-on-a-verified-event-and-says-who-signed"),
        pytest.param(
            DoorMode.ENFORCE,
            _is_refused,
            DoorVerdict(act=False, refused="signer", detail="'service-trainer' is not an identity that may sign"),
            1,
            id="enforce-refuses-with-the-reason-and-the-checks-own-sentence",
        ),
        pytest.param(
            DoorMode.ENFORCE,
            _cannot_read_the_keys,
            DoorVerdict(act=False, retry=True, detail="the public keys 'service-catalog' publishes could not be read"),
            1,
            id="enforce-asks-again-when-the-keys-were-unreadable",
        ),
        pytest.param(DoorMode.OBSERVE, _fails_on_its_own, KeyError, 1, id="observe-lets-a-doors-own-fault-propagate"),
    ],
)
def test_a_door_acts_on_an_event_only_as_its_mode_and_signature_check_allow(
    mode: DoorMode, check: Callable[[], VerifiedSignature], expected: DoorVerdict | type[Exception], checks_run: int
) -> None:
    runs: list[str] = []

    def verify() -> VerifiedSignature:
        runs.append("verify")
        return check()

    try:
        answered: DoorVerdict | type[Exception] = judge(verify, mode)
    except Exception as exc:
        answered = type(exc)

    assert answered == expected
    assert len(runs) == checks_run, f"the check ran {len(runs)} times"
