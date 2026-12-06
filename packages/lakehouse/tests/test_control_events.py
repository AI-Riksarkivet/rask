"""Unit tests for the control-plane change-event primitives: the event's id order and the builder every emit site calls.

What the row-writing emitter does with an event (signs it, writes its row, swallows a failure) is driven through
maintenance's own start (`services/maintenance/tests/test_maintenance_signs_what_it_emits.py`); the relay that
publishes the row is the catalog's (`services/catalog/tests/test_an_event_owed_is_kept_until_the_bus_takes_it.py`).
"""

import asyncio
from typing import Any, cast

from lakehouse.events.control_emit import emit_control
from lakehouse.events.control_events import CatalogControlEvent, ControlAction


def _evt(action: ControlAction = "grant_added", **over: Any) -> CatalogControlEvent:
    base: dict[str, Any] = {"object_type": "grant", "object_id": "table:db1$t", "actor": "user:alice"}
    base.update(over)
    return CatalogControlEvent(action=action, **base)


def test_control_events_made_in_turn_order_by_their_ids_as_they_were_made() -> None:
    """The id an outbox stages an event under lists the events of one moment in the order they were made."""
    made = [_evt().event_id for _ in range(64)]

    assert sorted(made) == made


# ── the emit helper the endpoints call ───────────────────────────────────────────────────────────────


class _Recorded:
    """A control emitter keeping each event it is handed."""

    def __init__(self) -> None:
        self.events: list[CatalogControlEvent] = []

    async def emit(self, event: CatalogControlEvent) -> None:
        self.events.append(event)


def test_an_event_the_model_refuses_is_neither_raised_nor_emitted() -> None:
    """A door calls the helper after its change committed, so an event it cannot build must not fail the request."""
    em = _Recorded()

    asyncio.run(emit_control(em, action=cast(ControlAction, "no_such_action"), object_type="table", object_id="table:db1$t", actor="user:alice"))

    assert em.events == []


def test_emit_control_hands_the_emitter_the_event_it_built() -> None:
    em = _Recorded()

    asyncio.run(emit_control(em, action="table_renamed", object_type="table", object_id="table:db1$t", actor="user:alice", extra={"from": "t", "to": "t2"}))

    [emitted] = em.events
    assert (emitted.action, emitted.object_id, emitted.actor, emitted.extra) == ("table_renamed", "table:db1$t", "user:alice", {"from": "t", "to": "t2"})
