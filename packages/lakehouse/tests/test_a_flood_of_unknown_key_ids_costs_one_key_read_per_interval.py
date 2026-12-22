"""Signed events naming key ids their signer does not publish cost one read of its key list per interval.

A key id is the event's own unverified text, so a forger choosing a fresh one per event would otherwise buy a read of the
secret store each time. A key id the pace declines is judged when its event is redelivered, on any read begun since.
"""

from collections.abc import Sequence

from lakehouse.events.published_keys import KEY_REFRESH_INTERVAL_SECONDS, PublishedKeys
from lakehouse.events.signing import KeySourceUnavailableError


SIGNER = "kubernetes~system:serviceaccount:default:rask-sa-catalog"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_unknown_key_ids_force_one_read_per_interval_and_each_is_judged_on_a_read_since_it_was_first_met() -> None:
    clock, reads, store_down = _Clock(), [], [False]

    def fetch(identity: str) -> dict[str, str]:
        reads.append(clock.now)
        return {"keys": "published-key"} if identity == SIGNER and not store_down[0] else {}

    keys = PublishedKeys(fetch, clock=clock)
    answers: list[Sequence[str] | str] = []

    def unknown(kid: str, at: float) -> None:
        clock.now = at
        source = keys.for_event(kid)
        source.published(SIGNER)
        try:
            answers.append(source.refresh(SIGNER))
        except KeySourceUnavailableError:
            answers.append("declined")

    keys.for_event(None).published(SIGNER)
    unknown("forged-1", 1.0)
    unknown("forged-2", 2.0)
    unknown("forged-1", 3.0)
    unknown("forged-2", 1.0 + KEY_REFRESH_INTERVAL_SECONDS)
    # A good read at 100, then the store stops answering: the read that fails at 101 counts toward the pace too.
    clock.now = 100.0
    keys.for_event(None).published(SIGNER)
    store_down[0] = True
    down: list[Sequence[str] | str] = []
    for second in range(101, 108):
        clock.now = float(second)
        try:
            down.append(keys.for_event(f"forged-{second}").refresh(SIGNER))
        except KeySourceUnavailableError:
            down.append("declined")

    assert (answers, down, reads) == (
        [("published-key",), "declined", ("published-key",), ("published-key",)],
        ["declined"] * 7,
        [0.0, 1.0, 1.0 + KEY_REFRESH_INTERVAL_SECONDS, 100.0, 101.0],
    )
