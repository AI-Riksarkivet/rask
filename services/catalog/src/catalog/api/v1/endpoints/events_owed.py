"""The doors of the events the bus refused, at ``/management/v1/events-owed``.

An event the catalog owes the bus and the bus can never take (too large, or a row that does not verify as this catalog's
own) is kept, refused with its reason, by the relay (`catalog.api.events_relay`). These doors list the refused events,
ask for one again (a retry marks it owed, and the relay's next tick publishes it if the bus takes it now) and end one an
operator will not send again. They ask the estate rungs an operator holds over events the lakehouse could not deliver,
``can_read_parked_events`` to list and ``can_replay_parked_events`` to retry or end, on the estate root, so no new grant is
made for them. A retry and an end are each recorded on the audit trail.

The router guard leaves this path to its handlers (``rungs._RESOURCES`` names none of it), so each gate is the route's
own dependency.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from lance_namespace import TransactionNotFoundError
from pydantic import ValidationError

from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep
from catalog.api.security import CurrentToken
from catalog.schemas import EndedEvent, RefusedEventsPage, RefusedEventSummary, RetriedEvent
from catalog.services import events_owed
from catalog.services.events_owed import RefusedEvent
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


async def require_can_read_refused_events(context: AuthzContextDep) -> None:
    """The list's gate: the caller holds ``can_read_parked_events`` on the estate root."""
    await door_gates.require_relation(context, relation="can_read_parked_events", obj=context.settings.fga_root_object)


async def require_can_retry_refused_events(context: AuthzContextDep) -> None:
    """The retry's gate: the caller holds ``can_replay_parked_events`` on the estate root."""
    await door_gates.require_relation(context, relation="can_replay_parked_events", obj=context.settings.fga_root_object)


management_router = APIRouter(prefix="/management/v1/events-owed", tags=["events-owed"])


def _summary(event: RefusedEvent) -> RefusedEventSummary:
    """``event`` as the list names it: the envelope's type and subject where its row holds an envelope."""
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
    after: Annotated[int | None, Query(ge=0, description="The `next` an earlier page answered, to read the page after it.")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> RefusedEventsPage:
    """The events the bus refused, oldest written first, a page at a time: ``next`` is the ``after`` of the page after
    this one, ``null`` once this page reached the last. A retried event leaves the list, and comes back if the bus refuses
    it again."""
    async with database.reading() as session:
        page = await events_owed.refused_page(session, after=after, limit=limit)
    return RefusedEventsPage(events=[_summary(event) for event in page.events], next=page.next)


@management_router.post("/{event_id}/retry", dependencies=[Depends(require_can_retry_refused_events)])
async def retry_refused_event(event_id: str, database: DatabaseDep, token: CurrentToken) -> RetriedEvent:
    """Ask for the refused event ``event_id`` again: it is owed from now, and the relay publishes it on its next tick,
    where the bus takes it, or refuses it again with the reason it finds then.
    \f

    Raises:
        TransactionNotFoundError: No refused event has the id.
    """
    async with database.writing() as session:
        owed = await events_owed.ask_again(session, event_id)
    if owed is None:
        raise TransactionNotFoundError(f"no refused event has the id {event_id[:200]!r}")
    audit(AuditAction.EVENTS_OWED_RETRY, AuditOutcome.SUCCESS, subject=caller_subject(token), resource=f"event:{owed.event_id}", topic=owed.topic)
    return RetriedEvent(event_id=owed.event_id)


@management_router.delete("/{event_id}", dependencies=[Depends(require_can_retry_refused_events)])
async def end_refused_event(event_id: str, database: DatabaseDep, token: CurrentToken) -> EndedEvent:
    """End the refused event ``event_id``, which an operator will not ask for again: its row is deleted, it leaves the
    refused list, and nothing sends it. Only a refused event ends here; an owed one is the relay's.
    \f

    Raises:
        TransactionNotFoundError: No refused event has the id.
    """
    async with database.writing() as session:
        ended = await events_owed.end_refused(session, event_id)
    if ended is None:
        raise TransactionNotFoundError(f"no refused event has the id {event_id[:200]!r}")
    audit(AuditAction.EVENTS_OWED_END, AuditOutcome.SUCCESS, subject=caller_subject(token), resource=f"event:{ended.event_id}", topic=ended.topic)
    return EndedEvent(event_id=ended.event_id)
