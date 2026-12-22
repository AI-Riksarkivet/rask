"""Each catalog replica checks the signature of every control event it follows and counts the ones it refuses.

Anyone the bus lets publish on `catalog.control.v1` can name any actor, so an event is a claim until its signature
verifies. The count in `catalog.signature.refused` raises the alarm whether or not a console is polling the feed.
"""

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from catalog.api import control_lane
from catalog.api.control_lane import TOPIC, ControlLane, KeysUnavailableError
from catalog.api.dependencies import request_settings
from catalog.api.events_relay import attach_published_keys
from catalog.core.config import get_settings
from lakehouse.events.bus_delivery import Delivery
from lakehouse.governed.secrets import SecretStore
from lakehouse.governed.signing_key import signing_public_secret
from tests.catalog_settings import catalog_settings
from tests.secret_store_double import SecretStoreDouble


CATALOG = "kubernetes~system:serviceaccount:default:rask-sa-catalog"
MAINTENANCE = "kubernetes~system:serviceaccount:default:rask-sa-maintenance"

#: Says warehouse `wh-acme` is gone, which a forged event would tell every reader of the feed.
FORGED_DELETE: dict[str, Any] = {
    "event_id": "forged-delete",
    "occurred_at": "2026-10-18T12:00:00+00:00",
    "action": "warehouse_deleted",
    "object_type": "warehouse",
    "object_id": "warehouse:wh-acme",
    "actor": "user:dex~mallory",
    "extra": {"namespaces_dropped": ["wh-acme$sales"], "project": "acme"},
}

#: The catalog's own announcement that `beta` was dropped, naming it by its uuid and its name.
GENUINE_DROP: dict[str, Any] = {
    "event_id": "genuine-drop",
    "occurred_at": "2026-10-18T12:00:01+00:00",
    "action": "namespace_dropped",
    "object_type": "namespace",
    "object_id": "namespace:7d2e4c19-8a3b-4e6f-b1d0-5c9a2e8f3b47",
    "object_name": "wh-beta$sales",
    "actor": "user:dex~alice",
    "extra": {},
}


class _Lane:
    """A catalog app's lane, both signers, and what the lane counts."""

    def __init__(self, client: TestClient, lane: ControlLane, catalog: Any, maintenance: Any, reader: InMemoryMetricReader) -> None:
        self.client = client
        self.catalog = catalog
        self.maintenance = maintenance
        self._lane = lane
        self._reader = reader
        self._handed = 0

    def hand(self, event: dict[str, Any]) -> None:
        """Hand `event` to the lane on the app's loop, in the envelope the bus carries it in."""
        self._handed += 1
        delivery = Delivery(subject=TOPIC, body=json.dumps({"data": event}).encode(), sequence=self._handed, attempt=1)
        portal = self.client.portal
        assert portal is not None, "the client was never entered, so the app has no loop to hand the event on"
        portal.call(self._lane.handle, delivery)

    def refused(self) -> dict[str, int]:
        """`catalog.signature.refused` by reason, as the lane counted it."""
        counted: dict[str, int] = {}
        data = self._reader.get_metrics_data()
        for resource in getattr(data, "resource_metrics", []) or []:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    if metric.name == "catalog.signature.refused":
                        for point in metric.data.data_points:
                            if point.value:
                                counted[str(point.attributes["lance.catalog.reason"])] = int(point.value)
        return counted


def _unsigned(_catalog: Any, _maintenance: Any) -> dict[str, Any]:
    return FORGED_DELETE


def _signed_by_a_signer_whose_role_is_not_this_actions(_catalog: Any, maintenance: Any) -> dict[str, Any]:
    """Maintenance announces the delete as its own act. It names no person, so only the signer's role can refuse it."""
    return maintenance.sign_control({**FORGED_DELETE, "actor": None})


@pytest.fixture
def lane(
    monkeypatch: pytest.MonkeyPatch, event_signer: Any, secret_store: SecretStoreDouble, secret_session: SecretStore, respx_allows_unused_routes: None
) -> Iterator[_Lane]:
    """A catalog app following the control topic, with both signers' keys in the secret store."""
    monkeypatch.setenv("LANCE_S3_ACCESS_KEY_ID", "k")
    monkeypatch.setenv("LANCE_S3_SECRET_ACCESS_KEY", "s")
    monkeypatch.setenv("LANCE_CONTROL_EMIT_ENABLED", "true")
    # A catalog that emits must be given a bus address. Nothing here publishes on it.
    monkeypatch.setenv("RASK_BUS_URL", "nats://bus.test:4222")
    monkeypatch.setenv("RASK_BUS_USER", "catalog")
    get_settings.cache_clear()
    catalog, maintenance = event_signer(CATALOG), event_signer(MAINTENANCE)
    settings = catalog_settings(
        LANCE_CONTROL_EMIT_ENABLED="true",
        RASK_SIGNATURE_DOORS="enforce",
        RASK_EVENT_SIGNERS=[CATALOG, MAINTENANCE],
        RASK_EVENT_DELEGATORS=[CATALOG],
        RASK_CONTROL_SIGNER_ROLES={"catalog": [CATALOG], "maintenance": [MAINTENANCE]},
    )
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("lance.catalog")
    monkeypatch.setattr(control_lane, "_signature_refused", meter.create_counter("catalog.signature.refused"))
    app = FastAPI()
    app.dependency_overrides[request_settings] = lambda: settings
    attach_published_keys(app, secret_session)
    for signer in (catalog, maintenance):
        secret_store.hold(signing_public_secret(signer.identity), {"keys": signer.public})
    try:
        with TestClient(app) as client:
            yield _Lane(client, ControlLane(app, settings), catalog, maintenance, reader)
    finally:
        get_settings.cache_clear()


def test_a_message_that_is_no_control_event_is_passed_over(lane: _Lane) -> None:
    """A message the lane cannot read must not stop the events behind it."""
    lane.hand({"event_id": "not-an-event", "action": "no_such_action"})
    lane.hand(lane.catalog.sign_control(GENUINE_DROP, on_behalf_of=GENUINE_DROP["actor"]))

    assert lane.refused() == {}


@pytest.fixture
def keys_unread_for(lane: _Lane, secret_store: SecretStoreDouble, monkeypatch: pytest.MonkeyPatch) -> Callable[[int], respx.Route]:
    """`keys_unread_for(n)` makes the first `n` reads of the catalog's keys fail, and the lane wait no time between reads."""
    monkeypatch.setattr(control_lane, "_KEY_READ_SECONDS", 0.0)

    def _unread(reads: int) -> respx.Route:
        keys = secret_store.hold(signing_public_secret(CATALOG), httpx.Response(503))
        keys.side_effect = [httpx.Response(503)] * reads + [SecretStoreDouble.held({"keys": lane.catalog.public})]
        return keys

    return _unread


@pytest.mark.parametrize(
    ("forge", "reason"),
    [
        pytest.param(_unsigned, "unsigned", id="unsigned"),
        pytest.param(_signed_by_a_signer_whose_role_is_not_this_actions, "signer", id="signed-by-another-role"),
    ],
)
def test_an_event_whose_keys_are_read_on_the_lanes_last_try_is_judged_and_counted(
    lane: _Lane, keys_unread_for: Callable[[int], respx.Route], forge: Callable[[Any, Any], dict[str, Any]], reason: str
) -> None:
    """A secret store that is away says nothing about the signature, so the event is judged again until its keys are read.

    An unknown key id is refused only after the list was read once more.
    """
    keys_unread_for(control_lane._KEY_READS - 1)

    lane.hand(lane.catalog.sign_control(GENUINE_DROP, on_behalf_of=GENUINE_DROP["actor"]))
    lane.hand(forge(lane.catalog, lane.maintenance))

    assert lane.refused() == {reason: 1}


@pytest.mark.parametrize(
    ("wait_again_seconds", "reads", "given_up"),
    [
        pytest.param(300.0, control_lane._KEY_READS + 1, "the lane waited for keys moments ago", id="moments-after-a-wait-it-is-judged-once"),
        pytest.param(0.0, 2 * control_lane._KEY_READS, "could not be read on 5 tries", id="once-the-time-has-passed-it-is-waited-for-again"),
    ],
)
def test_the_lane_waits_for_keys_once_in_a_while_not_for_every_event(  # noqa: PLR0913 — the case, and what drives and reads the lane
    lane: _Lane, keys_unread_for: Callable[[int], respx.Route], monkeypatch: pytest.MonkeyPatch, wait_again_seconds: float, reads: int, given_up: str
) -> None:
    """The lane takes one event at a time, so a wait for keys holds back every event behind it.

    An event that comes soon after such a wait, and whose keys cannot be read, is judged once and given up.
    """
    monkeypatch.setattr(control_lane, "_WAIT_AGAIN_SECONDS", wait_again_seconds)
    keys = keys_unread_for(reads)
    with pytest.raises(KeysUnavailableError, match="could not be read on 5 tries"):
        lane.hand(lane.catalog.sign_control(GENUINE_DROP, on_behalf_of=GENUINE_DROP["actor"]))

    with pytest.raises(KeysUnavailableError, match=given_up):
        lane.hand(lane.catalog.sign_control({**GENUINE_DROP, "event_id": "genuine-drop-behind"}, on_behalf_of=GENUINE_DROP["actor"]))

    assert (lane.refused(), keys.call_count) == ({}, reads)
