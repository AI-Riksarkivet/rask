"""The commit feed: the endpoint a client polls to follow new commits (ADR 0231).

The cursor is the stream's sequence, the same on every replica, so any replica answers any cursor. A page of a caller judged
table by table names at most one OpenFGA batch of tables, because every other request shares that server: a page naming 150
tables cost it about 10,000 database queries.
"""

import logging
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, NamespaceNotFoundError, ServiceUnavailableError, TableNotFoundError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError

from catalog.api.authz import decisions
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.commit_feed_verdicts import Judgement, SignatureRule, Verdicts, judge_signature
from catalog.api.dependencies import Resolver, ResolverDep, app_wire
from catalog.api.events_relay import published_keys
from catalog.api.load_shed import Seats
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier
from catalog.core.storable import MAX_INTEGER
from catalog.schemas import CommitEvent, CommitEvents
from lakehouse.events.bus import Bus, BusUnavailableError, StreamPage
from lakehouse.events.bus_delivery import Delivery
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.door_verdict import DoorMode
from lakehouse.events.lineage_events import DatasetUuids, dataset_uuids
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.governed.fga_reads import CHECKS_PER_BATCH


log = logging.getLogger(__name__)

management_router = APIRouter(prefix="/management/v1/commit-events", tags=["events"])

#: The stream the commit topic is kept on, a name the chart declares too.
STREAM: Final = "LINEAGE"
MAX_LIMIT: Final = 500
DEFAULT_LIMIT: Final = 100
#: The relation that reads every event, asked on the estate root.
EVENT_FEED_RELATION: Final = "can_read_event_feed"
#: This endpoint's name in the audit trail.
_DOOR: Final = "commit-events"
#: The names on `app.state` of this replica's seats and verdicts.
SEATS_STATE: Final = "commit_feed_seats"
VERDICTS_STATE: Final = "commit_feed_verdicts"

type Outcome = Literal["served", "unparseable", "refused", "hidden", "unidentified"]
type PageOutcome = Literal["read", "reset"]

_meter = metrics.get_meter("lance.catalog")
_pages = _meter.create_counter(
    "catalog.commit_feed.pages",
    unit="{page}",
    description="Pages of the commit feed served, by outcome: read, or reset (the stream no longer held what followed the caller's cursor).",
)
_events = _meter.create_counter(
    "catalog.commit_feed.events",
    unit="{event}",
    description="Messages the commit feed read, by outcome: served; unparseable (no CloudEvent with an OpenLineage event) and "
    "refused (its signature was refused), each counted once a replica; hidden (the caller may not see every table it names); "
    "or unidentified (it names a dataset without a table uuid, which only a reader of the whole feed is served).",
)
_checks = _meter.create_counter(
    "catalog.commit_feed.signature_checks",
    unit="{check}",
    description="Message signatures checked for the commit feed: once a replica for each message, and again while its signers' keys cannot be read.",
)
_unreadable = _meter.create_counter(
    "catalog.commit_feed.unreadable",
    unit="{read}",
    description="Pages of the commit feed answered 503 because the message bus did not answer.",
)


def create_series() -> None:
    """Create the feed's series at 0 when the catalog starts, so an alert sees the first failure as an increase."""
    _unreadable.add(0)
    _checks.add(0)
    for outcome in ("read", "reset"):
        _pages.add(0, {"lance.catalog.outcome": outcome})


async def _seated(request: Request, context: AuthzContextDep) -> AsyncIterator[None]:
    """Hold one of this replica's seats until the answer is sent, which a request without a signed-in caller never takes.

    Raises:
        ThrottlingError: Every seat is taken.
        UnauthenticatedError: Authorization is on and nobody is signed in.
        ServiceUnavailableError: Authorization is on and has no client.
    """
    decisions.authorization(context)
    with app_wire(request, SEATS_STATE, Seats).seated():
        yield


class _Read(BaseModel):
    """One announcement the page read, with every table it names."""

    model_config = ConfigDict(frozen=True)

    seq: int
    envelope: dict[str, Any]
    tables: tuple[DatasetUuids, ...]
    #: Whether it names a dataset without a table uuid, about which no permission can be asked.
    unidentified: bool


class _Filter(BaseModel):
    """The uuids the filters name, `None` for a filter not given."""

    model_config = ConfigDict(frozen=True)

    table: str | None = None
    namespace: str | None = None

    def matches(self, read: _Read) -> bool:
        """Whether the announcement names the table, and a table of the namespace."""
        table = self.table is None or any(named.table_uuid == self.table for named in read.tables)
        namespace = self.namespace is None or any(named.namespace_uuid == self.namespace for named in read.tables)
        return table and namespace


@management_router.get("", dependencies=[Depends(_seated)])
async def follow_commit_events(
    *,
    request: Request,
    context: AuthzContextDep,
    resolver: ResolverDep,
    since: Annotated[
        int | None,
        Query(
            ge=0,
            le=MAX_INTEGER,
            description="The cursor of the last page the caller read. Omit it for the newest events; 0 reads from the oldest event still kept.",
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_LIMIT,
            description="The most messages one call reads, before the filters and permissions are applied. A page ends earlier when its events would name "
            f"more than {CHECKS_PER_BATCH} tables.",
        ),
    ] = DEFAULT_LIMIT,
    table: Annotated[str | None, Query(description="Only events that name this table, given by its id.")] = None,
    namespace: Annotated[
        str | None,
        Query(description="Only events that name a table directly in this namespace, given by its id. Tables in the namespaces beneath it are not matched."),
    ] = None,
) -> CommitEvents:
    """List the commits made since a cursor, on the tables the caller may see.

    Any signed-in caller may ask. An event is served to a caller holding `can_get_metadata` on every table it names. A caller
    holding `can_read_event_feed` on the estate is served every event, including those that name data outside the catalog.
    Pass `cursor` back as the next `since`, also after a page without events: it moves past the events that were left out.
    `reset` is true when the events that followed `since` are no longer kept.

    Refused with 401 when nobody is signed in; 404 when a filter names a table or namespace that does not exist or that the
    caller may not see; 400 when `namespace` names a warehouse; 429 with `Retry-After` when too many pages are being read at
    once; and 503 when the events or the permissions cannot be read.
    """
    reads_all = await _reads_every_event(context)
    wanted = await _filter(context, resolver, reads_all=reads_all, table=table, namespace=namespace)
    bus = app_wire(request, "bus", Bus, none_is_off=True)
    if bus is None:
        raise ServiceUnavailableError("this catalog is named no bus, so the commit topic's stream cannot be read")
    tables_at_most = None if reads_all else CHECKS_PER_BATCH
    page = await _page(request, context.settings, bus, wanted=wanted, since=since, limit=limit, tables_at_most=tables_at_most)
    unidentified = 0 if reads_all or decisions.authorization(context) is None else sum(read.unidentified for read in page.reads)
    visible = await _visible(context, page.reads, reads_all=reads_all)
    served = [CommitEvent(seq=read.seq, event=read.envelope) for read in visible]
    outcome: PageOutcome = "reset" if page.reset else "read"
    _pages.add(1, {"lance.catalog.outcome": outcome})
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
    """Whether the caller is served every event, as everybody is with authorization off."""
    if (authz := decisions.authorization(context)) is None:
        return True
    root = context.settings.fga_root_object
    return (await authz.batch_check(EVENT_FEED_RELATION, [root])).get(root, False)


async def _filter(context: AuthzContext, resolver: Resolver, *, reads_all: bool, table: str | None, namespace: str | None) -> _Filter:
    """The uuids the filters name.

    Raises:
        TableNotFoundError: The table does not exist or the caller may not see it.
        NamespaceNotFoundError: The namespace does not exist or the caller may not see it.
        InvalidInputError: `namespace` names a warehouse.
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
    if reads_all or (authz := decisions.authorization(context)) is None:
        return True
    return (await authz.batch_check("can_get_metadata", [obj])).get(obj, False)


class _Page(BaseModel):
    """One read of the stream: the announcements that passed the filters and the signature check, and where it ended."""

    model_config = ConfigDict(frozen=True)

    reads: list[_Read]
    cursor: int
    reset: bool


type _Verifier = Callable[[dict[str, Any]], Judgement]


async def _page(request: Request, settings: Settings, bus: Bus, *, wanted: _Filter, since: int | None, limit: int, tables_at_most: int | None) -> _Page:
    """Read and judge one page, in a worker thread since 500 messages are 2.3 MB of JSON and as many signatures.

    Raises:
        ServiceUnavailableError: The bus did not answer.
    """
    try:
        page = await bus.read(STREAM, settings.lineage_topic, after=since or 0, limit=limit, oldest=since == 0)
    except BusUnavailableError as exc:
        _unreadable.add(1)
        log.warning("commit_feed_unreadable", extra={"error": str(exc)[:300]})
        raise ServiceUnavailableError("the commit topic's stream could not be read") from exc
    verdicts = app_wire(request, VERDICTS_STATE, Verdicts)
    verify = _verifier(request, settings)
    return await run_in_threadpool(_judged_page, page, wanted=wanted, since=since, verdicts=verdicts, verify=verify, tables_at_most=tables_at_most)


def _judged_page(page: StreamPage, *, wanted: _Filter, since: int | None, verdicts: Verdicts, verify: _Verifier, tables_at_most: int | None) -> _Page:
    """The page's messages judged in order, up to one that must wait or would ask about too many tables.

    The cursor stops before that message, so the next page starts there. Without `since` the newest announcements within the
    bound are kept instead.
    """
    reads: list[_Read] = []
    asked: frozenset[str] = frozenset()
    ends_early = None if since is None else tables_at_most
    cursor = page.begun_after(since or 0)
    for message in page.messages:
        judged = _judged(message, wanted=wanted, verdicts=verdicts, verify=verify)
        if judged == "again":
            break
        if isinstance(judged, _Read):
            joined = asked if ends_early is None else _asked_with(asked, judged, tables_at_most=ends_early)
            if joined is None:
                break
            asked = joined
            reads.append(judged)
        cursor = message.sequence
    if tables_at_most is not None and since is None:
        reads = _newest_within(reads, tables_at_most=tables_at_most)
    return _Page(reads=reads, cursor=cursor, reset=page.gap)


def _asks(read: _Read) -> frozenset[str]:
    """The objects asked about to judge `read`, none for one that is refused to such a reader without asking."""
    if read.unidentified:
        return frozenset()
    return frozenset(fga_ids.table_object(str(named.table_uuid)) for named in read.tables)


def _asked_with(asked: frozenset[str], read: _Read, *, tables_at_most: int) -> frozenset[str] | None:
    """The objects a page asks about once `read` joins it, or `None` where they would be too many.

    The first announcement always joins, however many tables it names, so a follower never stalls on one.
    """
    joined = asked | _asks(read)
    return joined if not asked or len(joined) <= tables_at_most else None


def _newest_within(reads: list[_Read], *, tables_at_most: int) -> list[_Read]:
    """The newest of `reads` that together ask about at most `tables_at_most` objects, in the stream's order."""
    asked: frozenset[str] = frozenset()
    kept = 0
    for read in reversed(reads):
        joined = _asked_with(asked, read, tables_at_most=tables_at_most)
        if joined is None:
            break
        asked, kept = joined, kept + 1
    return reads[len(reads) - kept :]


def _judged(message: Delivery, *, wanted: _Filter, verdicts: Verdicts, verify: _Verifier) -> _Read | Literal["passed", "again"]:
    """The announcement to serve, `passed` for a message left out, or `again` when its signers' keys could not be read."""
    key = Verdicts.key_of(message.body)
    kept = verdicts.kept(key)
    if kept in {"unparseable", "refused"}:
        return "passed"
    read = _announcement(message)
    if read is None:
        if verdicts.keep(key, "unparseable"):
            _counted("unparseable", 1)
        return "passed"
    if not wanted.matches(read):
        return "passed"
    if kept == "admitted":
        return read
    judgement = verify(read.envelope["data"])
    verdict = judgement.verdict
    if verdict.retry:
        return "again"
    if verdict.act:
        verdicts.admit(key, judgement)
        return read
    if verdicts.keep(key, "refused"):
        _counted("refused", 1)
    return "passed"


def _announcement(message: Delivery) -> _Read | None:
    """The announcement a message carries, or `None` when it is no CloudEvent with an OpenLineage event."""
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


def _verifier(request: Request, settings: Settings) -> _Verifier:
    """The check of an event's signature against the estate's signers. Blocking: it may read a key from the store."""
    keys = published_keys(request.app)
    rule = SignatureRule(mode=settings.signature_doors, signers=settings.event_signers, delegators=settings.event_delegators)

    def judgement_on(arrived: dict[str, Any]) -> Judgement:
        if rule.mode is not DoorMode.OFF:
            _checks.add(1)
        return judge_signature(arrived, keys=keys, rule=rule)

    return judgement_on


async def _visible(context: AuthzContext, reads: Sequence[_Read], *, reads_all: bool) -> list[_Read]:
    """The announcements the caller may see: those whose every table it may describe, unless it reads the whole feed.

    One that names no table, or a dataset without a table uuid, is left out, because no permission can be asked about it.
    """
    if reads_all or (authz := decisions.authorization(context)) is None:
        return list(reads)
    objects = sorted({obj for read in reads for obj in _asks(read)})
    allowed = await authz.batch_check("can_get_metadata", objects) if objects else {}
    return [read for read in reads if read.tables and not read.unidentified and all(allowed.get(obj) for obj in _asks(read))]


def _counted(outcome: Outcome, amount: int) -> None:
    if amount:
        _events.add(amount, {"lance.catalog.outcome": outcome})


__all__ = [
    "DEFAULT_LIMIT",
    "EVENT_FEED_RELATION",
    "MAX_LIMIT",
    "SEATS_STATE",
    "STREAM",
    "VERDICTS_STATE",
    "create_series",
    "follow_commit_events",
    "management_router",
]
