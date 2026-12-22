"""Control events, which tell of changes such as a grant: the order their ids sort in."""

from typing import Any

from lakehouse.events.control_events import CatalogControlEvent, ControlAction


def _evt(action: ControlAction = "grant_added", **over: Any) -> CatalogControlEvent:
    base: dict[str, Any] = {"object_type": "grant", "object_id": "table:db1$t", "actor": "user:alice"}
    base.update(over)
    return CatalogControlEvent(action=action, **base)


def test_control_events_made_in_turn_order_by_their_ids_as_they_were_made() -> None:
    made = [_evt().event_id for _ in range(64)]

    assert sorted(made) == made
