"""The producers' real events and the commit feed's verifier agree, end to end, with nothing standing in for either.

[[LH-064]]. Each producer is tested against the signing SEAM and the verifier against its own fixtures, so both halves can
be green while they disagree about the document. They did once: a verifier checked a model's dump while every producer
signed the dict it publishes, and the dump grew bags the wire never carried, so an honest producer's signature failed.
Nothing in either suite could see it.

THE PRODUCERS' REAL BUILDERS, NOT A HAND-WRITTEN EVENT. What each service actually publishes is what has to verify: the
maintenance emitter builds its own shape, and the catalog's stamps a PERSON as the author. A fixture that carried the same
facets for both would prove they agree with the fixture. The signature is made by the root conftest's `EventSigner`, which
writes the wire format from the contract alone, so the verifier is checked for conformance and not against the code that
signs.

THE VERIFIER'S REAL FUNCTION: the commit feed judges every event it serves from the topic both producers publish on with
`catalog.api.commit_feed_verdicts.judge_signature`, over the event exactly as it arrived, and reads the signers' published
keys where the catalog reads them, from the secret store, which the suite's double answers.

TWO SHAPES, because they are genuinely different: self-signed (maintenance), and a declared delegation (the catalog,
acting for the person it authenticated).
"""

from typing import Any

import pytest

from catalog.api.commit_feed_verdicts import SignatureRule, judge_signature
from lakehouse.events.door_verdict import DoorMode, DoorVerdict
from lakehouse.events.published_keys import PublishedKeys
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import published_key_fetch
from tests.secret_store_double import SecretStoreDouble


#: The person the catalog acts for, as the principal key their Dex connector maps to.
PERSON = "dex~08a8684b-db88-4b73-90a9-3cd1661f5466"
CATALOG = "service-catalog"
#: Fixed, so an event is the same document on every run: a signature over a generated id would still verify, and a failure
#: would be unreadable against a body that changed underneath it.
RUN_ID = "0198e0f2-1b2c-7a3d-8e4f-5a6b7c8d9e0f"
EVENT_TIME = "2026-09-24T10:00:00Z"


def _maintenance_event(identity: str) -> dict[str, Any]:
    """What `services/maintenance` writes for the catalog's relay to publish, from its own builder."""
    from maintenance.core.lineage_emit import build_maintenance_event

    return build_maintenance_event(
        table_id="acme$events",
        namespace="acme",
        job_namespace="lance-maintenance",
        run_id=RUN_ID,
        event_time=EVENT_TIME,
        author=identity,
    )


def _catalog_event(author: str) -> dict[str, Any]:
    """What `services/catalog` publishes: authored by the signed-in PERSON, not by the service."""
    from catalog.core.lineage_emit import build_write_event

    return build_write_event(
        table_id="acme$events",
        namespace="acme",
        author=author,
        version=3,
        operation="insert",
        run_id=RUN_ID,
        event_time=EVENT_TIME,
        job_namespace="lance-catalog",
    )


#: `(name, builder, signer identity, on_behalf_of)`. The catalog is the only DELEGATED one, and that asymmetry is the point
#: rather than an inconsistency in the fixture.
PRODUCERS = [
    ("maintenance", _maintenance_event, "service-maintenance", None),
    ("catalog", _catalog_event, CATALOG, PERSON),
]


def _judged(event: dict[str, Any], identity: str, secrets: SecretStore) -> DoorVerdict:
    """The commit feed's verdict on ``event``, enforcing, with ``identity`` a listed signer and the catalog a delegator."""
    rule = SignatureRule(mode=DoorMode.ENFORCE, signers=frozenset({identity}), delegators=frozenset({CATALOG}))
    return judge_signature(event, keys=PublishedKeys(published_key_fetch(secrets)), rule=rule).verdict


@pytest.mark.parametrize(("name", "builder", "identity", "on_behalf_of"), [pytest.param(*p, id=p[0]) for p in PRODUCERS])
def test_the_feed_admits_what_this_producer_signs(  # noqa: PLR0913 — parametrized
    name: str, builder: Any, identity: str, on_behalf_of: str | None, event_signer: Any, secret_store: SecretStoreDouble, secret_session: SecretStore
) -> None:
    """IF THIS IS RED the producer and the verifier disagree about the document, and the commit feed passes over every
    sweep or catalog write from that service."""
    signer = event_signer(identity)
    secret_store.hold(f"signing-public-{identity}", {"keys": signer.public})
    event = signer.sign(builder(on_behalf_of or identity), on_behalf_of=on_behalf_of)

    verdict = _judged(event, identity, secret_session)

    assert (verdict.act, verdict.refused) == (True, None), verdict.detail


@pytest.mark.parametrize(("name", "builder", "identity", "on_behalf_of"), [pytest.param(*p, id=p[0]) for p in PRODUCERS])
def test_a_peers_key_is_refused_for_the_same_event(  # noqa: PLR0913 — parametrized
    name: str, builder: Any, identity: str, on_behalf_of: str | None, event_signer: Any, secret_store: SecretStoreDouble, secret_session: SecretStore
) -> None:
    """The control, per producer. Without it every admission above is equally consistent with a verifier that admits
    everything."""
    published, peer = event_signer(identity), event_signer(identity)
    secret_store.hold(f"signing-public-{identity}", {"keys": published.public})
    event = peer.sign(builder(on_behalf_of or identity), on_behalf_of=on_behalf_of)

    verdict = _judged(event, identity, secret_session)

    assert (verdict.act, verdict.refused) == (False, "kid"), verdict.detail
