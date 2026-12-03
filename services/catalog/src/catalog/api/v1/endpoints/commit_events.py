"""``GET /management/v1/commit-events``: the commit feed, a pipeline's and the console's way to follow new commits (ADR 0231).

Served from the commit topic's durable stream (``LINEAGE``, the topic ``RASK_LINEAGE_TOPIC`` names), as the control poll
serves the control topic's (``api/v1/endpoints/events.py``, ADR 0216): the caller passes back the cursor it was handed,
which is the stream's sequence and the same on every replica, so any replica answers any cursor. A caller naming no
``since`` is answered the newest ``limit`` messages, a new follower's baseline; ``since`` 0 reads from the oldest message
the stream still holds, which is how a follower reads everything retained. One page is one batched read of the stream
(`lakehouse.events.bus.Bus.read`): at most ``limit`` messages after the cursor, and the cursor moves to the last message
read, served or not, so a filtered follower of a quiet table costs what any other follower costs. ``reset`` is the
stream's own gap: retention removed what followed the cursor, or the stream was made again. A catalog named no bus cannot
say where the stream stands, and answers 503 rather than a cursor that would move a follower back.

**What a message must be to be served**, in this order, cheapest first: a structured CloudEvent whose ``data`` is an
OpenLineage run or dataset event (else passed over); matching the filters, an event naming a table of the ``table``
filter's uuid, or a table of the ``namespace`` filter's, so a follower of a quiet table pays for the read alone; signed by
a listed signer, under the signature doors' rule the lane of every other verifying door applies
(`lakehouse.events.door_verdict`, ``RASK_SIGNATURE_DOORS``): a refused event is passed over, and one whose signers' keys
cannot be read yet ends the page before it, so it is served once they can be; seen by the caller, who holds
``can_get_metadata`` on every table the event names (`lakehouse.events.lineage_events.dataset_uuids` of its outputs,
inputs and ``dataset``), asked in one batch a page over the page's distinct tables. An event naming no table, or naming
any dataset that carries no table uuid (an input whose name resolved to nothing when it was announced, a source outside
the catalog), is served to nobody but the event-feed account: a dataset no uuid identifies is one no grant can be asked
about, so a reader of the rest of the event would be shown it unjudged. Each replica keeps its verdict on a message
(`catalog.api.commit_feed_verdicts`), so a message every follower reads is parsed and checked once a replica, and an
unparseable or refused one is counted once a replica. The page is judged in one worker thread, off the serving loop.

**What one page asks the authorizer.** A page judged per table names at most one OpenFGA batch of tables
(`lakehouse.governed.fga_reads.CHECKS_PER_BATCH`, 50), since the seats bound how many pages run at once but not what one
page asks of the authorizer every door shares. Measured on the dev estate 2026-12-03 (one OpenFGA replica on Postgres):
a check cost 19 to 150 datastore queries, a page naming 150 tables took 581 ms and about 10,000 queries, and an
unrelated listing that took 33 ms alone took 1,487 ms beside four such pages, against about 80, 160 and 285 ms beside
one, two and four followers whose pages named at most 50. A read after a cursor ends before the first announcement that
would make its announcements name one table more, its cursor the last message read before it, so the next page starts
there and nothing after it is parsed or judged; the newest-messages read serves the newest announcements naming one
batch, its cursor at the head. The first announcement a page would serve is kept however many tables it names, so a
follower never stalls on one. The event-feed account's pages, and every page with authorization off, are bounded by
``limit`` alone.

**Who asks.** Any signed-in caller: the per-event rule is the whole decision, and a caller holding nothing is answered
pages of no events whose cursor still moves, so it can tell how many messages pass. A caller holding
``can_read_event_feed`` on the estate root (the estate's owner, an ``event_reader``) is one rung: it is asked once a
request, as a question, and its "yes" serves every event that passes the rules before the last, with no per-table
judging. With authorization off every event is served. A page that served an event or reset is audited
(``event_stream_opened``, naming this door); an empty one is not, so a polling follower does not flood the trail.

**How many at once.** A page takes one of the replica's commit feed seats once its caller is known
(`catalog.api.load_shed.Seats`, ``LANCE_COMMIT_FEED_MAX_CONCURRENT_PAGES``) and holds it until its answer is sent; past
them it is answered 429 with ``Retry-After``.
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

#: The stream the commit topic is kept on, as the chart's stream Job declares it.
STREAM: Final = "LINEAGE"
#: The most stream messages one page reads, and how many when the caller names no limit.
MAX_LIMIT: Final = 500
DEFAULT_LIMIT: Final = 100
#: The relation that reads every event, asked on the estate root.
EVENT_FEED_RELATION: Final = "can_read_event_feed"
#: The door's name on the audit trail, beside the control poll's.
_DOOR: Final = "commit-events"
#: Where the lifespan wires this replica's seats and its verdicts (`catalog.main`).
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
    description="Messages a page of the commit feed read, by outcome: served, passed over (unparseable: no structured "
    "CloudEvent carrying an OpenLineage event; refused: its signature refused by the signature doors' rule; each of these "
    "two counted once a replica, as it is first judged), hidden (the caller may not see every table it names) or "
    "unidentified (it names a dataset no table uuid identifies, which only the event-feed account is served).",
)
_checks = _meter.create_counter(
    "catalog.commit_feed.signature_checks",
    unit="{check}",
    description="Signatures of the commit topic's messages a replica checked for the commit feed: each message is checked "
    "once a replica and judged from the verdict kept when read again, except one whose signers' keys could not be read.",
)
_unreadable = _meter.create_counter(
    "catalog.commit_feed.unreadable",
    unit="{read}",
    description="Pages of the commit feed answered 503 because the bus did not answer the read of the commit topic's stream: "
    "a follower waits for its next poll, and nothing it follows is lost while the stream keeps it.",
)


def create_series() -> None:
    """Create the commit feed's series at 0 when the catalog starts, so its alert reads a first failure as an increase: a
    series born at 1 has no 0 before it."""
    _unreadable.add(0)
    _checks.add(0)
    for outcome in ("read", "reset"):
        _pages.add(0, {"lance.catalog.outcome": outcome})


async def _seated(request: Request, context: AuthzContextDep) -> AsyncIterator[None]:
    """Hold one of this replica's commit feed seats until the page's answer is sent, once its caller is known: a
    request nobody signed in to is answered 401 before it could take one.

    Raises:
        ThrottlingError: Every seat is taken.
        UnauthenticatedError: Authorization is on and nobody is signed in.
        ServiceUnavailableError: Authorization is on and unwired.
    """
    decisions.authorization(context)
    with app_wire(request, SEATS_STATE, Seats).seated():
        yield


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
            description="The last cursor the caller stored. Omitted, the page is the newest `limit` messages; 0 reads from the oldest message the "
            f"stream still holds. For a caller judged per table, a page after a cursor ends before the announcement that would make its "
            f"announcements name more than {CHECKS_PER_BATCH} distinct tables, and the newest page serves the newest announcements naming at "
            f"most {CHECKS_PER_BATCH}.",
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_LIMIT,
            description="The most stream messages one call reads. A page judged per table reads fewer where its announcements would name more "
            f"than {CHECKS_PER_BATCH} distinct tables; its cursor is the last message it read.",
        ),
    ] = DEFAULT_LIMIT,
    table: Annotated[str | None, Query(description="A table id: only events naming that table.")] = None,
    namespace: Annotated[str | None, Query(description="A namespace id: only events naming a table in that namespace.")] = None,
) -> CommitEvents:
    """The announcements of commits after ``since`` the caller may see, the cursor to pass back, and whether the stream no
    longer holds what came after ``since``.

    Raises:
        ServiceUnavailableError: The catalog is named no bus, the bus did not answer the read, or authorization is on
            and unwired.
        UnauthenticatedError: Authorization is on and nobody is signed in.
        ThrottlingError: The replica is serving as many pages as its seats allow.
        TableNotFoundError: The ``table`` filter names no table the caller may see.
        NamespaceNotFoundError: The ``namespace`` filter names no namespace the caller may see.
        InvalidInputError: The ``namespace`` filter names a warehouse, whose tables lie in namespaces of their own.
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
    """What one read of the stream gave a page: the announcements past the filters and the signature rule, the cursor
    after the last message read, and whether the stream no longer holds what followed the caller's cursor."""

    model_config = ConfigDict(frozen=True)

    reads: list[_Read]
    cursor: int
    reset: bool


type _Verifier = Callable[[dict[str, Any]], Judgement]


async def _page(request: Request, settings: Settings, bus: Bus, *, wanted: _Filter, since: int | None, limit: int, tables_at_most: int | None) -> _Page:
    """The announcements the stream holds after ``since`` that parse, match ``wanted`` and whose signature the doors'
    rule admits: after the newest ``limit`` messages for no ``since``, from the oldest the stream holds for 0, naming at
    most ``tables_at_most`` distinct tables (`_judged_page`). Judged in a worker thread, since a page of 500 parses 2.3 MB
    of JSON and may check as many signatures.

    Raises:
        ServiceUnavailableError: The bus did not answer the read.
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
    """``page``'s messages judged in the stream's order, up to one whose signers' keys could not be read and, for a
    reader judged per table (``tables_at_most`` given), up to the announcement that would make the page's announcements
    ask about more than ``tables_at_most`` tables (`_asks`). Either ends a read after a cursor before that message, the
    cursor on the last message read before it, so the next page starts there. The newest-messages read (no ``since``)
    keeps its newest announcements within the bound instead, its cursor at the head. The first announcement is kept
    however many tables it names, so a follower never stalls on one."""
    reads: list[_Read] = []
    asked: frozenset[str] = frozenset()
    ends_early = None if since is None else tables_at_most
    cursor = min(since or 0, page.end)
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
    """The objects the authorizer is asked about to judge ``read`` for a reader judged per table: each table it names,
    and none for one such a reader is never served (it names a dataset no table uuid identifies)."""
    if read.unidentified:
        return frozenset()
    return frozenset(fga_ids.table_object(str(named.table_uuid)) for named in read.tables)


def _asked_with(asked: frozenset[str], read: _Read, *, tables_at_most: int) -> frozenset[str] | None:
    """The objects a page asks about once ``read`` joins announcements asking about ``asked``, or ``None`` where they
    would be more than ``tables_at_most``; the first announcement that asks about anything always joins."""
    joined = asked | _asks(read)
    return joined if not asked or len(joined) <= tables_at_most else None


def _newest_within(reads: list[_Read], *, tables_at_most: int) -> list[_Read]:
    """The newest of ``reads`` that together ask about at most ``tables_at_most`` objects, in the stream's order."""
    asked: frozenset[str] = frozenset()
    kept = 0
    for read in reversed(reads):
        joined = _asked_with(asked, read, tables_at_most=tables_at_most)
        if joined is None:
            break
        asked, kept = joined, kept + 1
    return reads[len(reads) - kept :]


def _judged(message: Delivery, *, wanted: _Filter, verdicts: Verdicts, verify: _Verifier) -> _Read | Literal["passed", "again"]:
    """``message`` as an announcement to serve; ``passed`` for one passed over, and ``again`` for one whose signers'
    keys could not be read, which ends the page before it.

    A verdict already kept on it is used as it is (`catalog.api.commit_feed_verdicts`); a message the filters do not
    want is passed over before its signature is checked, so its verdict waits for a follower that wants it.
    """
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


def _verifier(request: Request, settings: Settings) -> _Verifier:
    """The signature doors' judgement on an OpenLineage event against the signers the estate lists (the catalog and
    maintenance both announce on the commit topic), and until when an admission is believed
    (`catalog.api.commit_feed_verdicts.judge_signature`). Blocking (a key read is a store read), so called from the page's
    worker thread."""
    keys = published_keys(request.app)
    rule = SignatureRule(mode=settings.signature_doors, signers=settings.event_signers, delegators=settings.event_delegators)

    def judgement_on(arrived: dict[str, Any]) -> Judgement:
        if rule.mode is not DoorMode.OFF:
            _checks.add(1)
        return judge_signature(arrived, keys=keys, rule=rule)

    return judgement_on


async def _visible(context: AuthzContext, reads: Sequence[_Read], *, reads_all: bool) -> list[_Read]:
    """Those of ``reads`` the caller may see: every one for the event-feed account and with authorization off, else each
    whose every table the caller holds ``can_get_metadata`` on, asked over the page's distinct tables (`_asks`), which
    `_judged_page` bounds to one batch; an event naming no table, or a dataset no table uuid identifies, seen by nobody."""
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
