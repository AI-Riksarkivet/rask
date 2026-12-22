"""The commit feed accepts the signature on every event the catalog and maintenance publish.

Each service's own code builds the event and the feed's own function judges it, so a change to either that alters the
signed document shows here. The signer is the suite's, written from the published format and not from the code that signs.
"""

from typing import Any

import pytest

from catalog.api.commit_feed_verdicts import SignatureRule, judge_signature
from lakehouse.events.door_verdict import DoorMode, DoorVerdict
from lakehouse.events.published_keys import PublishedKeys
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import published_key_fetch
from tests.secret_store_double import SecretStoreDouble


#: The person the catalog acts for.
PERSON = "dex~08a8684b-db88-4b73-90a9-3cd1661f5466"
CATALOG = "service-catalog"
#: Fixed, so that a failure shows the same event on every run.
RUN_ID = "0198e0f2-1b2c-7a3d-8e4f-5a6b7c8d9e0f"
EVENT_TIME = "2026-09-24T10:00:00Z"


def _maintenance_event(identity: str) -> dict[str, Any]:
    """An event as maintenance builds it, signed for itself."""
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
    """An event as the catalog builds it. Its author is the signed-in person."""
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


#: `(name, builder, signer identity, on_behalf_of)`. Only the catalog signs on behalf of somebody else.
PRODUCERS = [
    ("maintenance", _maintenance_event, "service-maintenance", None),
    ("catalog", _catalog_event, CATALOG, PERSON),
]


def _judged(event: dict[str, Any], identity: str, secrets: SecretStore) -> DoorVerdict:
    """The feed's verdict on `event` when `identity` is a listed signer and the catalog may sign for others."""
    rule = SignatureRule(mode=DoorMode.ENFORCE, signers=frozenset({identity}), delegators=frozenset({CATALOG}))
    return judge_signature(event, keys=PublishedKeys(published_key_fetch(secrets)), rule=rule).verdict


@pytest.mark.parametrize(("name", "builder", "identity", "on_behalf_of"), [pytest.param(*p, id=p[0]) for p in PRODUCERS])
def test_the_feed_admits_what_this_producer_signs(  # noqa: PLR0913 — parametrized
    name: str, builder: Any, identity: str, on_behalf_of: str | None, event_signer: Any, secret_store: SecretStoreDouble, secret_session: SecretStore
) -> None:
    """The commit feed leaves out an event whose signature it does not accept, so no follower would see that service's."""
    signer = event_signer(identity)
    secret_store.hold(f"signing-public-{identity}", {"keys": signer.public})
    event = signer.sign(builder(on_behalf_of or identity), on_behalf_of=on_behalf_of)

    verdict = _judged(event, identity, secret_session)

    assert (verdict.act, verdict.refused) == (True, None), verdict.detail
