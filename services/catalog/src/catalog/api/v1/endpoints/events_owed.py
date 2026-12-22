"""The endpoints that list, retry and end the events the bus refused.

The router-wide guard only authenticates these paths, so each route carries its own permission check.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from lance_namespace import TransactionNotFoundError
from pydantic import ValidationError

from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.api.security import CurrentToken
from catalog.core.storable import MAX_INTEGER
from catalog.schemas import EndedEvent, RefusedEventsPage, RefusedEventSummary, RetriedEvent
from catalog.services import events_owed
from catalog.services.events_owed import RefusedEvent
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


async def require_can_read_refused_events(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_read_parked_events` on the estate root."""
    await door_gates.require_relation(context, relation="can_read_parked_events", obj=context.settings.fga_root_object)


async def require_can_retry_refused_events(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_replay_parked_events` on the estate root."""
    await door_gates.require_relation(context, relation="can_replay_parked_events", obj=context.settings.fga_root_object)


management_router = APIRouter(prefix="/management/v1/events-owed", tags=["events-owed"])


def _summary(event: RefusedEvent) -> RefusedEventSummary:
    """The event as the list answers it, without a type or subject when its body is no valid CloudEvent."""
    try:
        envelope = CloudEvent.model_validate_json(event.body)
    except ValidationError:
        envelope = None
    return RefusedEventSummary(
        event_id=event.event_id,
        topic=event.topic,
        type=envelope.type if envelope is not None else None,
        subject=envelope.subject if envelope is not None else None,
        refusal=event.refusal,
        owed_at=event.owed_at,
        refused_at=event.settled_at,
    )


@management_router.get("/refused", dependencies=[Depends(require_can_read_refused_events)])
async def list_refused_events(
    database: DatabaseDep,
    after: Annotated[int | None, Query(ge=0, le=MAX_INTEGER, description="The `next` an earlier page answered, to read the page after it.")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> RefusedEventsPage:
    """List the events the message bus refused, oldest first, a page at a time.

    Requires `can_read_parked_events` on the estate. `next` is the `after` of the following page, and `null` on the last.
    A retried event leaves the list, and comes back if the bus refuses it again.
    """
    async with database.reading() as session:
        page = await events_owed.refused_page(session, after=after, limit=limit)
    return RefusedEventsPage(events=[_summary(event) for event in page.events], next=page.next)


@management_router.post("/{event_id}/retry", dependencies=[Depends(require_can_retry_refused_events)])
async def retry_refused_event(event_id: str, database: DatabaseDep, token: CurrentToken) -> RetriedEvent:
    """Send a refused event to the message bus again.

    Requires `can_replay_parked_events` on the estate. The event is sent shortly after the answer, so read the refused
    events to learn whether the bus refused it again, and why. Refused with 404 when no refused event has the id.
    """
    async with database.writing() as session:
        owed = await events_owed.ask_again(session, event_id)
    if owed is None:
        raise TransactionNotFoundError(f"no refused event has the id {event_id[:200]!r}")
    audit(AuditAction.EVENTS_OWED_RETRY, AuditOutcome.SUCCESS, subject=caller_subject(token), resource=f"event:{owed.event_id}", topic=owed.topic)
    return RetriedEvent(event_id=owed.event_id)


@management_router.delete("/{event_id}", dependencies=[Depends(require_can_retry_refused_events)])
async def end_refused_event(event_id: str, database: DatabaseDep, token: CurrentToken) -> EndedEvent:
    """Delete a refused event, which is then never sent.

    Requires `can_replay_parked_events` on the estate. Refused with 404 when no refused event has the id, which includes an
    event still waiting to be sent.
    """
    async with database.writing() as session:
        ended = await events_owed.end_refused(session, event_id)
    if ended is None:
        raise TransactionNotFoundError(f"no refused event has the id {event_id[:200]!r}")
    audit(AuditAction.EVENTS_OWED_END, AuditOutcome.SUCCESS, subject=caller_subject(token), resource=f"event:{ended.event_id}", topic=ended.topic)
    return EndedEvent(event_id=ended.event_id)
