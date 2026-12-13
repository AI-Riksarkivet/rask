"""The commit feed keeps its admission of a signed event no longer than the key list the signature was judged on is
believed (`catalog.api.commit_feed_verdicts`): a key withdrawn from its signer's list stops serving what it signed when
the key reader would read the list again, never a key TTL after the verdict.

Driven on the real verdicts and the real key reader over one clock the test moves: the list is read at 0 listing K1,
the signer's list moves to K2 at 1, an event K1 signed is verified at 59 from the list read at 0, and the admission
holds while that list is believed and is judged again, and refused, once it is not.
"""

from typing import Any

from catalog.api.commit_feed_verdicts import SignatureRule, Verdicts, judge_signature
from lakehouse.events.door_verdict import DoorMode
from lakehouse.events.published_keys import KEY_TTL_SECONDS, PublishedKeys


CATALOG = "kubernetes~system:serviceaccount:default:rask-sa-catalog"


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_an_admission_is_judged_again_once_the_key_list_it_used_is_past_its_ttl(event_signer: Any) -> None:  # noqa: ANN401 — the root conftest's EventSigner factory
    clock = _Clock()
    first, second = event_signer(CATALOG), event_signer(CATALOG)
    published = {"keys": first.public}
    keys = PublishedKeys(lambda identity: dict(published) if identity == CATALOG else {}, clock=clock)
    verdicts = Verdicts(10, clock=clock)
    rule = SignatureRule(mode=DoorMode.ENFORCE, signers=frozenset({CATALOG}), delegators=frozenset({CATALOG}))
    facets = {"rask_author": {"name": CATALOG, "sub": CATALOG}, "rask_lance": {"operation": "insert"}}

    def signed(run: str) -> dict[str, Any]:
        return first.sign({"eventType": "COMPLETE", "eventTime": "2026-12-03T12:00:00+00:00", "run": {"runId": run, "facets": facets}, "outputs": []})

    event, message = signed("r-1"), Verdicts.key_of(b"the stored body")
    assert judge_signature(signed("read-at-0"), keys=keys, rule=rule).verdict.act
    clock.now, published["keys"] = 1.0, second.public

    clock.now = 59.0
    admitted = judge_signature(event, keys=keys, rule=rule)
    verdicts.admit(message, admitted)
    clock.now = KEY_TTL_SECONDS - 0.1
    while_believed = verdicts.kept(message)
    clock.now = KEY_TTL_SECONDS
    once_past = verdicts.kept(message)
    judged_again = judge_signature(event, keys=keys, rule=rule)

    assert (admitted.verdict.act, while_believed, once_past) == (True, "admitted", None)
    assert (judged_again.verdict.act, judged_again.verdict.refused is not None) == (False, True)


def test_past_its_bound_the_feed_forgets_the_verdict_read_least_recently() -> None:
    """At most ``kept`` verdicts are kept (`LANCE_COMMIT_FEED_VERDICTS_KEPT`): a page reading a verdict keeps it, and the
    one read least recently goes first."""
    verdicts = Verdicts(2, clock=_Clock())
    first, second, third = (Verdicts.key_of(body) for body in (b"first", b"second", b"third"))
    verdicts.keep(first, "refused")
    verdicts.keep(second, "unparseable")
    verdicts.kept(first)

    verdicts.keep(third, "refused")

    assert [verdicts.kept(key) for key in (first, second, third)] == ["refused", None, "refused"]
