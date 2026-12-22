"""The endpoint that polls the governance changes of the whole estate (ADR 0216).

The cursor is the stream's sequence, the same on every replica, so any replica answers any poller. The stream holds every
project's changes, so the permission is asked on the estate's root object, which no project's admin holds.
"""

import logging
from typing import Annotated, Final

from fastapi import APIRouter, Query, Request
from lance_namespace import ServiceUnavailableError

from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.control_lane import STREAM, TOPIC, control_event_in, judge
from catalog.api.dependencies import app_wire
from catalog.core.config import Settings
from catalog.core.storable import MAX_INTEGER
from catalog.schemas import EventsResponse
from lakehouse.events.bus import Bus, BusUnavailableError
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/events", tags=["events"])

#: The most events one answer reads off the stream, and how many of the newest a new poller is answered.
PAGE_SIZE: Final = 512


@management_router.get("")
async def poll_control_events(
    *,
    request: Request,
    context: AuthzContextDep,
    since: Annotated[int, Query(ge=0, le=MAX_INTEGER, description="The last cursor the caller was answered. 0 answers the newest events.")] = 0,
) -> EventsResponse:
    """List the governance changes made anywhere in the estate since a cursor.

    Requires `can_observe_events` on the estate. The answer carries the cursor to pass next time, and `reset` is true when
    the events that followed `since` are no longer kept. An event says that something changed: read the object itself for its
    state. Refused with 403 without the permission, and with 503 when the events or the permission cannot be read.
    """
    await door_gates.require_relation(context, relation="can_observe_events", obj=context.settings.fga_root_object)
    events, cursor, reset = await _served(request, context.settings, since)
    # An empty poll is not audited, so a polling client does not flood the trail.
    if events or reset:
        audit(
            AuditAction.EVENT_STREAM_OPENED,
            AuditOutcome.SUCCESS,
            subject=caller_subject(context.token),
            resource=context.settings.fga_root_object,
            delivered=len(events),
            reset=reset,
        )
    return EventsResponse(events=events, cursor=cursor, reset=reset)


async def _served(request: Request, settings: Settings, since: int) -> tuple[list[CatalogControlEvent], int, bool]:
    """The verified events after `since`, the cursor after them, and whether the stream lost what followed `since`.

    An event whose signing keys cannot be read yet ends the page before it, so a later poll serves it. A process that emits
    no control events, or is named no bus, serves none.
    """
    bus = app_wire(request, "bus", Bus, none_is_off=True)
    if bus is None or not settings.control_emit_enabled:
        return [], 0, False
    try:
        page = await bus.read(STREAM, TOPIC, after=since, limit=PAGE_SIZE)
    except BusUnavailableError as exc:
        raise ServiceUnavailableError("the control events could not be read") from exc
    events: list[CatalogControlEvent] = []
    cursor = page.begun_after(since)
    for message in page.messages:
        carried = control_event_in(message)
        if carried is not None:
            arrived, event = carried
            verdict = await judge(request.app, settings, arrived, event=event)
            if verdict.retry:
                break
            if verdict.act:
                events.append(event)
        cursor = message.sequence
    return events, cursor, page.gap
