"""``GET /management/v1/commit-events``: the commit feed, a pipeline's and the console's way to follow new commits (ADR 0231).

Served from the commit topic's durable stream (``LINEAGE``, the topic ``RASK_LINEAGE_TOPIC`` names), as the control poll
serves the control topic's (``api/v1/endpoints/events.py``, ADR 0216): the caller passes back the cursor it was handed,
which is the stream's sequence and the same on every replica, so any replica answers any cursor. A caller naming no
``since`` is answered the newest ``limit`` messages, a new follower's baseline; ``since`` 0 reads from the oldest message
the stream still holds, which is how a follower reads everything retained. One page is one read of the stream (`lakehouse.events.bus.Bus.read`): at most ``limit`` messages after the cursor, and the cursor moves to the last
message read, served or not, so a filtered follower of a quiet table costs what any other follower costs. ``reset`` is
the stream's own gap: retention removed what followed the cursor, or the stream was made again.

**What a message must be to be served**, in this order: a structured CloudEvent whose ``data`` is an OpenLineage run or
dataset event (else passed over); signed by a listed signer, under the signature doors' rule the lane of every other
verifying door applies (`lakehouse.events.door_verdict`, ``RASK_SIGNATURE_DOORS``): a refused event is passed over, and
one whose signers' keys cannot be read yet ends the page before it, so it is served once they can be; seen by the
caller, who holds ``can_get_metadata`` on every table the event names (`lakehouse.events.lineage_events.dataset_uuids`
of its outputs, inputs and ``dataset``), asked in one batch a page over the page's distinct tables. An event naming no
table, or naming any dataset that carries no table uuid (an input whose name resolved to nothing when it was announced,
a source outside the catalog), is served to nobody but the event-feed account: a dataset no uuid identifies is one no
grant can be asked about, so a reader of the rest of the event would be shown it unjudged. And matching the filters, an event naming a table of the
``table`` filter's uuid, or a table of the ``namespace`` filter's.

**Who asks.** Any signed-in caller: the per-event rule is the whole decision, and a caller holding nothing is answered
pages of no events. A caller holding ``can_read_event_feed`` on the estate root (the estate's owner, an ``event_reader``)
is one rung: it is asked once a request, as a question, and its "yes" serves every event that passes the first two rules,
with no per-table judging. With authorization off every event is served. A page that served an event or reset is audited
(``event_stream_opened``, naming this door); an empty one is not, so a polling follower does not flood the trail.
"""

import logging
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, NamespaceNotFoundError, ServiceUnavailableError, TableNotFoundError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import Resolver, ResolverDep, app_wire
from catalog.api.events_relay import published_keys
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier
from catalog.schemas import CommitEvent, CommitEvents
from lakehouse.events.bus import Bus, BusUnavailableError
from lakehouse.events.bus_delivery import Delivery
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.door_verdict import DoorMode, DoorVerdict
from lakehouse.events.door_verdict import judge as judge_door
from lakehouse.events.lineage_events import DatasetUuids, dataset_uuids
from lakehouse.events.signing import signature_of, verify_signature
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/commit-events", tags=["events"])

#: The stream the commit topic is kept on, as the chart's stream Job declares it.
STREAM: Final = "LINEAGE"
#: The most stream messages one page reads, and how many when the caller names no limit.
MAX_LIMIT: Final = 500
DEFAULT_LIMIT: Final = 100
#: The relation that reads every event, asked on the estate root.
EVENT_FEED_RELATION: Final = "can_read_event_feed"
#: The door's name on the audit trail, beside the control poll's.
_DOOR: Final = "commit-events"

type Outcome = Literal["served", "unparseable", "refused", "hidden", "unidentified"]

_meter = metrics.get_meter("lance.catalog")
_pages = _meter.create_counter("catalog.commit_feed.pages", unit="{page}", description="Pages of the commit feed served.")
_events = _meter.create_counter(
    "catalog.commit_feed.events",
    unit="{event}",
    description="Messages a page of the commit feed read, by outcome: served, passed over (unparseable: no structured "
    "CloudEvent carrying an OpenLineage event; refused: its signature refused by the signature doors' rule), hidden "
    "(the caller may not see every table it names) or unidentified (it names a dataset no table uuid identifies, which "
    "only the event-feed account is served).",
)
_unreadable = _meter.create_counter(
    "catalog.commit_feed.unreadable",
    unit="{read}",
    description="Pages of the commit feed answered 503 because the bus did not answer the read of the commit topic's stream: "
    "a follower waits for its next poll, and nothing it follows is lost while the stream keeps it.",
)


def create_series() -> None:
    """Create the commit feed's unlabelled series at 0 when the catalog starts, so its alert reads a first failure as an
    increase: a series born at 1 has no 0 before it."""
    _unreadable.add(0)
    _pages.add(0)


class _Read(BaseModel):
    """One message the page read that is an announcement: its sequence, its envelope as published, and every table it names."""

    model_config = ConfigDict(frozen=True)

    seq: int
    envelope: dict[str, Any]
    tables: tuple[DatasetUuids, ...]
    #: Whether a dataset it names carries no table uuid, so no grant can be asked about it.
    unidentified: bool


class _Filter(BaseModel):
    """The uuid a ``table`` filter names, and the uuid a ``namespace`` filter names; ``None`` for a filter not asked."""

    model_config = ConfigDict(frozen=True)

    table: str | None = None
    namespace: str | None = None

    def matches(self, read: _Read) -> bool:
        """Whether ``read`` names a table of the filtered uuid and a table of the filtered namespace."""
        table = self.table is None or any(named.table_uuid == self.table for named in read.tables)
        namespace = self.namespace is None or any(named.namespace_uuid == self.namespace for named in read.tables)
        return table and namespace


@management_router.get("")
async def follow_commit_events(
    *,
    request: Request,
    context: AuthzContextDep,
    resolver: ResolverDep,
    since: Annotated[
        int | None,
        Query(
            ge=0,
            description="The last cursor the caller stored. Omitted, the page is the newest `limit` messages; 0 reads from the oldest message the "
            "stream still holds.",
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT, description="The most stream messages one call reads.")] = DEFAULT_LIMIT,
    table: Annotated[str | None, Query(description="A table id: only events naming that table.")] = None,
    namespace: Annotated[str | None, Query(description="A namespace id: only events naming a table in that namespace.")] = None,
) -> CommitEvents:
    """The announcements of commits after ``since`` the caller may see, the cursor to pass back, and whether the stream no
    longer holds what came after ``since``.

    Raises:
        ServiceUnavailableError: The bus did not answer the read, or authorization is on and unwired.
        UnauthenticatedError: Authorization is on and nobody is signed in.
        TableNotFoundError: The ``table`` filter names no table the caller may see.
        NamespaceNotFoundError: The ``namespace`` filter names no namespace the caller may see.
        InvalidInputError: The ``namespace`` filter names a warehouse, whose tables lie in namespaces of their own.
    """
    reads_all = await _reads_every_event(context)
    wanted = await _filter(context, resolver, reads_all=reads_all, table=table, namespace=namespace)
    bus = app_wire(request, "bus", Bus, none_is_off=True)
    if bus is None:
        return CommitEvents(events=[], cursor=0, reset=False)
    page = await _page(request, context.settings, bus, since=since, limit=limit)
    unidentified = 0 if reads_all or decisions.authorization(context) is None else sum(read.unidentified for read in page.reads)
    visible = await _visible(context, page.reads, reads_all=reads_all)
    served = [CommitEvent(seq=read.seq, event=read.envelope) for read in visible if wanted.matches(read)]
    _pages.add(1)
    _counted("served", len(served))
    _counted("unidentified", unidentified)
    _counted("hidden", len(page.reads) - len(visible) - unidentified)
    if served or page.reset:
        audit(
            AuditAction.EVENT_STREAM_OPENED,
            AuditOutcome.SUCCESS,
            subject=caller_subject(context.token),
            resource=context.settings.fga_root_object,
            door=_DOOR,
            delivered=len(served),
            reset=page.reset,
        )
    return CommitEvents(events=served, cursor=page.cursor, reset=page.reset)


async def _reads_every_event(context: AuthzContext) -> bool:
    """Whether the caller holds the estate's event-feed relation: asked once a request, as a question, and a "no" leaves
    every event to be judged on its tables. Every event with authorization off.

    Raises:
        ServiceUnavailableError: Authorization is on and unwired.
        UnauthenticatedError: Authorization is on and nobody is signed in.
    """
    if (authz := decisions.authorization(context)) is None:
        return True
    root = context.settings.fga_root_object
    return (await authz.batch_check(EVENT_FEED_RELATION, [root])).get(root, False)


async def _filter(context: AuthzContext, resolver: Resolver, *, reads_all: bool, table: str | None, namespace: str | None) -> _Filter:
    """The uuids the filters name, each resolved once through the request's ``resolver``; a name the caller may not see
    is refused as an absent one is.

    Raises:
        TableNotFoundError: ``table`` names no table the caller may see.
        NamespaceNotFoundError: ``namespace`` names no namespace the caller may see.
        InvalidInputError: ``namespace`` names a warehouse.
    """
    table_uuid = namespace_uuid = None
    if table is not None:
        resolved = await resolver.table(parse_identifier(table))
        table_uuid = resolved.require_uuid() if resolved.location is not None else None
        if table_uuid is None or not await _sees(context, fga_ids.table_object(table_uuid), reads_all=reads_all):
            raise TableNotFoundError(f"no table {table!r} to follow")
    if namespace is not None:
        segments = parse_identifier(namespace)
        if len(segments) < 2:
            raise InvalidInputError(f"{namespace!r} names a warehouse: filter by a namespace inside it")
        namespace_uuid = await resolver.namespace_uuid(segments)
        if namespace_uuid is None or not await _sees(context, fga_ids.namespace_object(namespace_uuid), reads_all=reads_all):
            raise NamespaceNotFoundError(f"no namespace {namespace!r} to follow")
    return _Filter(table=table_uuid, namespace=namespace_uuid)


async def _sees(context: AuthzContext, obj: str, *, reads_all: bool) -> bool:
    """Whether the caller may see ``obj``: the event-feed account sees every one, and with authorization off everyone does."""
    if reads_all or (authz := decisions.authorization(context)) is None:
        return True
    return (await authz.batch_check("can_get_metadata", [obj])).get(obj, False)


class _Page(BaseModel):
    """What one read of the stream gave a page: the announcements past the signature rule, the cursor after the last
    message read, and whether the stream no longer holds what followed the caller's cursor."""

    model_config = ConfigDict(frozen=True)

    reads: list[_Read]
    cursor: int
    reset: bool


async def _page(request: Request, settings: Settings, bus: Bus, *, since: int | None, limit: int) -> _Page:
    """The announcements the stream holds after ``since`` that parse and whose signature the doors' rule admits: after the
    newest ``limit`` messages for no ``since``, from the oldest the stream holds for 0.

    Raises:
        ServiceUnavailableError: The bus did not answer the read.
    """
    try:
        page = await bus.read(STREAM, settings.lineage_topic, after=since or 0, limit=limit, oldest=since == 0)
    except BusUnavailableError as exc:
        _unreadable.add(1)
        log.warning("commit_feed_unreadable", extra={"error": str(exc)[:300]})
        raise ServiceUnavailableError("the commit topic's stream could not be read") from exc
    reads: list[_Read] = []
    cursor = min(since or 0, page.end)
    for message in page.messages:
        read = _announcement(message)
        if read is None:
            _counted("unparseable", 1)
        else:
            verdict = await _judged(request, settings, read.envelope["data"])
            if verdict.retry:
                break
            if verdict.act:
                reads.append(read)
            else:
                _counted("refused", 1)
        cursor = message.sequence
    return _Page(reads=reads, cursor=cursor, reset=page.gap)


def _announcement(message: Delivery) -> _Read | None:
    """The announcement ``message`` carries, or ``None`` for one that is no structured CloudEvent whose ``data`` is an
    OpenLineage run or dataset event."""
    envelope = message.envelope()
    try:
        data = CloudEvent.model_validate(envelope).data
    except ValidationError:
        return None
    run, dataset = data.get("run"), data.get("dataset")
    if not isinstance(run, dict) and not isinstance(dataset, dict):
        return None
    named = [dataset] if isinstance(dataset, dict) else []
    for side in ("outputs", "inputs"):
        listed = data.get(side)
        named += listed if isinstance(listed, list) else []
    named_uuids = [dataset_uuids(entry) for entry in named]
    tables = tuple(uuids for uuids in named_uuids if uuids.table_uuid is not None)
    return _Read(seq=message.sequence, envelope=envelope or {}, tables=tables, unidentified=len(tables) < len(named_uuids))


async def _judged(request: Request, settings: Settings, arrived: dict[str, Any]) -> DoorVerdict:
    """The signature doors' verdict on the OpenLineage event ``arrived``, judged over its data exactly as published,
    against the signers the estate lists: the catalog and maintenance both announce on the commit topic."""
    mode = settings.signature_doors
    if mode is DoorMode.OFF:
        return DoorVerdict(act=True)
    claim = signature_of(arrived)
    source = published_keys(request.app).for_event(claim.kid if claim else None)
    signers, delegators = settings.event_signers, settings.event_delegators
    return await run_in_threadpool(judge_door, lambda: verify_signature(arrived, source=source, signers=signers, delegators=delegators), mode)


async def _visible(context: AuthzContext, reads: list[_Read], *, reads_all: bool) -> list[_Read]:
    """Those of ``reads`` the caller may see: every one for the event-feed account and with authorization off, else each
    whose every table the caller holds ``can_get_metadata`` on, asked in one batch over the page's distinct tables; an
    event naming no table, or a dataset no table uuid identifies, seen by nobody."""
    if reads_all or (authz := decisions.authorization(context)) is None:
        return reads
    objects = sorted({fga_ids.table_object(str(named.table_uuid)) for read in reads for named in read.tables})
    allowed = await authz.batch_check("can_get_metadata", objects) if objects else {}
    return [
        read
        for read in reads
        if read.tables and not read.unidentified and all(allowed.get(fga_ids.table_object(str(named.table_uuid))) for named in read.tables)
    ]


def _counted(outcome: Outcome, amount: int) -> None:
    if amount:
        _events.add(amount, {"lance.catalog.outcome": outcome})


__all__ = ["DEFAULT_LIMIT", "EVENT_FEED_RELATION", "MAX_LIMIT", "STREAM", "create_series", "follow_commit_events", "management_router"]
