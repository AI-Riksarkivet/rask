"""The tick that announces every committed version lineage's feed lacks: the commit is the outbox ([[LH-497]]).

A write is announced after its commit, as a row the catalog owes the bus (`catalog.services.owed_lineage`), and a crash
between the commit and that row loses the announcement while the version stays committed, so a pipeline following
``/events?since=`` never starts its next hop. This tick finds such a version from the table's own version log
(`catalog.services.commit_reconcile`) and seals it as the catalog announced it the first time: the same event, under
the run id derived from the commit, signed by the catalog for the author it recorded authorizing the commit (ADR 0187).
Its event id is the one the commit's own row holds or would hold, and the tick announces it by that row's state
(`catalog.services.owed_publisher.OwedPublisher.reannounce`), a path no door takes:

* no row: one is written owed and published, as a door does; counted and audited as re-announced once the bus took it,
  and left to the relay, uncounted, where it did not;
* a row owed: the relay sends it, so the tick does nothing, and neither counts, logs nor audits it;
* a row sent, whose commit the feed lacks all the same (a stream purged or recreated, its limits hit, a delivery
  parked): its stored body is published again, which the stream stores again outside its duplicate window and lineage
  records once by its key; counted and audited as re-announced only when the bus took it, and as unreadable otherwise;
* a row refused: nothing is published; counted on ``catalog.commit_reconcile.refused``, an operator's to ask for again
  or end at the refused events door, and never audited as announced.

An event the catalog sends unsigned by design (a write nobody authenticated, while it signs) is never written as a row,
and the tick does not announce it again either: no row could prove it the catalog's.

Each find is counted on ``catalog.commit_reconcile.reannounced``, each version the catalog recorded no author for on
``catalog.commit_reconcile.unauthored``, and each ref whose log could not be read on ``catalog.commit_reconcile.unreadable``,
as is each table, and the feed, that the store did not describe; each pages (`deploy/alerting/rules.yml`).

The same tick watches every released erasure obligation for a late derived table (ADR 0183 §5,
`catalog.services.erasure_derived.watch_released`): a table derived from the erased one, written before the release and
found only since, is listed on the obligation and counted on ``catalog.erasure.late_derived``, which pages, and a watch
that could not read what it judges counts ``catalog.erasure.late_derived_unwatched``, which pages too. It needs no commit
feed, so it runs whether or not lineage has created one.

THE TICK READS THE TABLES A DOOR FILED A COMMIT FOR, and no other ([[XC-204]]). Every door files an entry before a commit
it announces can land (`lakehouse.records.commit_records.file_pending`), so a table no entry names took no commit since
the tick last looked and costs it nothing: one listing of the entries, then the tables they name. An entry is removed
once it is older than a door's lease and the grace together, by a tick that read its table, or once no claim records
the table. A version committed past
every door files no entry, so a second timer walks every claimed table (:func:`walk`), at a period of its own: it is
what counts a version no door made, and what finds a lost announcement should an entry ever be lost.

Both run on the catalog's own timers (`catalog.api.timers`), once a window whatever the replica count. A tick that
overlaps another all the same (one that outlasts its window) announces a found version twice, which the derived run id
lands once on the feed; a mark one writes lower than another's costs a re-read, never a skipped version.
"""

import logging
from datetime import UTC, timedelta
from functools import partial
from typing import Literal

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import DescribeTableRequest, LanceNamespace, NamespaceNotFoundError, PermissionDeniedError, TableNotFoundError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, Field, SkipValidation

from catalog.api.dependencies import ObjectUuids, Resolver, app_wire, declared_base_judge, estate_namespace, namespace_for_table
from catalog.api.signing_gate import commit_ids_of
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import CatalogLineageSettings, Settings
from catalog.core.identifiers import parse_identifier
from catalog.core.lineage_emit import LineageEmitter, UnsignedMarkerError, WrittenCommit, run_inputs, seal_write_event
from catalog.services import commit_reconcile, erasure_derived, provenance, table_claims
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_publisher import OwedPublisher, Reannounced, Reannouncement, owed_body, said
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.process.correlation import continuing
from lakehouse.records import commit_records, location_claims
from lakehouse.records.location_claims import ClaimStore, LocationClaim
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

_meter = metrics.get_meter("lance.catalog")
_reannounced = _meter.create_counter(
    "catalog.commit_reconcile.reannounced",
    unit="{commit}",
    description="Committed versions whose announcement lineage's feed lacked past the grace, announced again from the "
    "version log ([[LH-497]]), by operation: one whose row was never written, written now and published, or one whose row "
    "was sent and the feed still lacks, published again and taken by the bus. A pipeline following the feed was not told "
    "until now.",
)
_unreadable = _meter.create_counter(
    "catalog.commit_reconcile.unreadable",
    unit="{read}",
    description="Reads and re-announcements the commit reconciler could not make: a table ref's version log past a point "
    "(the ref keeps its mark, and every lost announcement after it waits until it is read), a describe of a table it claims "
    "or of lineage's feed (nothing is announced for that table, or on that tick, until it is read), or a missing version "
    "it could not open or announce (it stays missing and the next tick tries again).",
)
_late_derived = _meter.create_counter(
    "catalog.erasure.late_derived",
    unit="{table}",
    description="Tables found derived from a released erasure obligation's table, whose write was declared before the release "
    "(ADR 0183): the subject may stand in them, and whoever may erase each records an obligation following the released one.",
)
_late_derived_unwatched = _meter.create_counter(
    "catalog.erasure.late_derived_unwatched",
    unit="{tick}",
    description="Ticks whose watch for late derived tables could not read the obligations, the input record, the edge list "
    "or a claim (ADR 0183): until it can, no late derived table is found.",
)
_refused = _meter.create_counter(
    "catalog.commit_reconcile.refused",
    unit="{commit}",
    description="Committed versions the feed lacks whose announcement's row the relay refused for good: nothing is published "
    "again; each is listed at the refused events door (`GET /management/v1/events-owed/refused`) for an operator to ask "
    "for again or end.",
)
_unauthored = _meter.create_counter(
    "catalog.commit_reconcile.unauthored",
    unit="{commit}",
    description="Committed versions of an operation the catalog announces for which the catalog recorded no author "
    "(ADR 0187): a commit made past every catalog door, which nothing can announce on anyone's behalf.",
)


def create_series() -> None:
    """Create each unlabelled counter's series at 0 when the catalog starts its timers, so its first count is an
    increase an alert can read: a series born at 1 has no 0 before it. `catalog.commit_reconcile.reannounced` is counted
    by operation, an open set, so its alert reads a new series as its first find."""
    for counter in (_unreadable, _late_derived, _late_derived_unwatched, _unauthored, _refused):
        counter.add(0)


class CommitReconcileTick(BaseModel):
    """What one tick did."""

    skipped: bool = False
    tables: int = 0
    reannounced: int = 0
    unauthored: int = 0
    unreadable: int = 0
    refused: int = 0
    late_derived: int = 0


class _LiveTable(BaseModel):
    """A table a held location claim names, as its name still describes it."""

    segments: list[str]
    location: str
    uuids: DatasetUuids


class _LiveTables(BaseModel):
    """The tables a tick reads, and how many claims named one it could not describe."""

    tables: list[_LiveTable] = Field(default_factory=list)
    #: Claims whose table the store did not describe: their versions are not read this tick, so nothing is announced for them.
    unreadable: list[LocationClaim] = Field(default_factory=list)


async def _live_tables(request: Request, settings: Settings, claims: list[LocationClaim]) -> _LiveTables:
    """The tables ``claims`` name, each whose name still describes to the claimed location.

    The claims, not a walk of the names: every table the catalog makes or registers takes one (ADR 0173 §6), across
    every warehouse, and it records the table's uuid. A claim kept for a trashed table, or one whose holder no longer
    describes to it (a rename or a drop in flight), names no live table this tick. A describe that failed otherwise is
    no answer about the name, so it is logged with its cause and counted, as an unreadable ref is.
    """
    store = table_claims.claim_store(settings)
    live = _LiveTables()
    # One reading of each namespace for the tick, as a request keeps one for itself.
    uuids = ObjectUuids(request, settings, resolver=Resolver(request, settings))
    for claim in claims:
        if claim.uuid is None or not claim.segments or await run_in_threadpool(table_claims.kept_in_trash, store, claim):
            continue
        try:
            ns = await namespace_for_table(request, settings, claim.segments)
            described = await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=claim.segments))
        except TableNotFoundError, NamespaceNotFoundError:
            continue
        except PermissionDeniedError:
            # The table's warehouse is deactivated (the resolver's quarantine): no door commits to it, so nothing is owed
            # until it is active again, when its marks are read from where they stand.
            continue
        except Exception as exc:  # noqa: BLE001 — a table this tick cannot reach is reached by the next; the others go on
            log.error("commit_reconcile_table_unreadable", extra={"table": claim.table, "error": str(exc)[:300]})
            _unreadable.add(1)
            live.unreadable.append(claim)
            continue
        location = str(described.location or "")
        if decoded_path(location) != claim.location:
            continue
        namespace_uuid = await uuids.namespace(claim.segments[:-1]) if len(claim.segments) > 1 else None
        live.tables.append(
            _LiveTable(
                segments=claim.segments,
                location=location,
                uuids=DatasetUuids(table_uuid=claim.uuid, namespace_uuid=namespace_uuid.object_uuid if namespace_uuid is not None else None),
            )
        )
    return live


class _Filed(BaseModel):
    """One table entries are filed for, beside what the claim on the location they name says of it now."""

    model_config = ConfigDict(frozen=True)

    pending: commit_records.PendingTable
    #: The claim that still records the table at that location; ``None`` when no entry reads, or no claim records it.
    claim: LocationClaim | None
    #: Whether the location is read and no claim there records the table: it is dropped for good or was never made, so
    #: no pass will read it and its entries only wait to lapse.
    gone: bool


def _filed(store: ClaimStore, pending: commit_records.PendingTable) -> _Filed:
    """``pending`` beside the claim on the location its entries name."""
    if pending.location is None:
        return _Filed(pending=pending, claim=None, gone=False)
    read = location_claims.read(store, pending.location)
    if read is None or read.claim.uuid != pending.table_uuid:
        return _Filed(pending=pending, claim=None, gone=True)
    return _Filed(pending=pending, claim=read.claim, gone=False)


def _feed_location(settings: CatalogLineageSettings, ns: LanceNamespace) -> str | None:
    """Where ``provenance$events`` lives, or ``None`` before lineage has created it.

    Raises:
        Exception: Whatever the describe raised other than the feed or its namespace not being there yet: a feed the
            store did not describe is not a feed that does not exist, so the tick stops rather than decides without it.
    """
    if not settings.provenance_namespace:
        return None
    try:
        described = native.call(ns, "describe_table", DescribeTableRequest(id=[*parse_identifier(settings.provenance_namespace), "events"]))
    except TableNotFoundError, NamespaceNotFoundError:
        return None
    return str(described.location or "") or None


async def _announce(
    emitter: LineageEmitter, *, request: Request, settings: Settings, so: StorageOptions, table: _LiveTable, commit: commit_reconcile.Commit
) -> Reannouncement:
    """Announce ``commit`` again by the state of its row, as its door announced it, for the author the catalog recorded
    authorizing it, in the trace of the request that made it (ADR 0209); ``PENDING`` where it is not the tick's to
    announce (its row is owed, emission is off, or the catalog sends it unsigned by design).

    Raises:
        Exception: The version could not be read back or sealed, or the catalog's database did not take its row.
    """
    readback = await run_in_threadpool(
        versions.read_version_and_schema,
        table.location,
        so,
        table.segments,
        judge=declared_base_judge(settings, app_wire(request, "database", Database)),
        pin_version=commit.version,
        branch=commit.branch,
    )
    publisher = app_wire(request, "owed_publisher", OwedPublisher, none_is_off=True)
    written = WrittenCommit(
        segments=table.segments,
        author=commit.author,
        version=commit.version,
        operation=commit.operation,
        known=table.uuids,
        branch=commit.branch,
        branch_identifier=commit.branch_identifier,
        schema_fields=readback.schema_fields,
        source_uri=readback.uri or table.location,
        inputs=run_inputs(commit.run),
        run=commit.run,
        commits_rows=commit.commits_rows,
        event_time=commit.committed_at,
    )
    with continuing(commit.traceparent):
        try:
            sealed = await seal_write_event(emitter, written, uuids=ObjectUuids(request, settings, resolver=Resolver(request, settings)))
        except UnsignedMarkerError:
            sealed = None
        if sealed is None or publisher is None:
            return Reannouncement(outcome=Reannounced.PENDING)
        # The commit's provenance, its inputs read off the version's own transaction properties, is recorded with its row.
        owed = OwedEvent(event_id=sealed.envelope.id, topic="lineage", body=owed_body(sealed.envelope))
        return await publisher.reannounce(owed, sealed.commit)


async def tick(ctx: Tick) -> CommitReconcileTick:
    """Announce every committed version past the grace that lineage's feed lacks, on each table a door filed a commit for.

    A table's lapsed entries are removed only by a pass that read every ref of it, or once no claim records the table: one
    this pass did not read (its store did not answer, its warehouse is deactivated, it is in the trash, a rename is in
    flight) keeps them, so the tick after it is readable again looks for what it holds. The provenance declared for a
    commit of each such table longer than the same lapse ago is deleted with them.
    """
    store = table_claims.claim_store(ctx.settings)
    lapse = _lapse(ctx.settings)
    pending = await run_in_threadpool(partial(commit_records.pending_tables, store.control_root, store.storage_options, lapse=lapse))
    filed = [await run_in_threadpool(_filed, store, table) for table in pending]
    done = await _reconcile(ctx, [table.claim for table in filed if table.claim is not None], event="commit_reconcile_tick")
    settled = [table for table in filed if table.gone or table.pending.table_uuid in done.read]
    lapsed = [path for table in settled for path in table.pending.lapsed]
    await run_in_threadpool(commit_records.settle_pending, store.control_root, store.storage_options, lapsed)
    await _drop_lapsed_declarations(ctx.request, [table.pending.table_uuid for table in settled], lapse=lapse)
    return done.tick


def _lapse(settings: Settings) -> timedelta:
    """How long a pending entry, and the declaration filed just before it, stands before a pass that read its table
    removes it: a door's lease and the grace."""
    return location_claims.LEASE + timedelta(seconds=settings.commit_reconcile_grace_seconds)


async def _drop_lapsed_declarations(request: Request, table_uuids: list[str], *, lapse: timedelta) -> None:
    """Delete the provenance declared for a commit of each of ``table_uuids`` longer than ``lapse`` ago on the database's
    clock (ADR 0231); a database that does not answer leaves them for the next pass."""
    if not table_uuids:
        return
    try:
        async with app_wire(request, "database", Database).writing() as session:
            dropped = await provenance.drop_lapsed(session, table_uuids, older_than=lapse)
    except Exception as exc:  # noqa: BLE001 — a declaration left now is deleted by a later pass
        log.warning("provenance_declarations_left", extra={"tables": len(table_uuids), "error": str(exc)[:300]})
        return
    if dropped:
        log.info("provenance_declarations_lapsed", extra={"tables": len(table_uuids), "declarations": dropped})


async def walk(ctx: Tick) -> CommitReconcileTick:
    """Announce every committed version past the grace that lineage's feed lacks, on every table the catalog claims, and
    count each version no door made.

    A table the walk could not read is filed (:func:`commit_records.file_pending`), so the tick reads it again within its
    own period and a table that stays unreadable keeps counting, rather than waiting a walk's period for each try. The
    provenance declared for a commit of each table it read longer than a door's lease and the grace ago is deleted.
    """
    store = table_claims.claim_store(ctx.settings)
    done = await _reconcile(ctx, await run_in_threadpool(location_claims.held_claims, store), event="commit_walk")
    await _drop_lapsed_declarations(ctx.request, sorted(done.read), lapse=_lapse(ctx.settings))
    for claim in done.unread:
        # Only where the tick runs to read the entry and remove it.
        if claim.uuid is not None and ctx.settings.commit_reconcile_period_seconds:
            await run_in_threadpool(partial(commit_records.file_pending, store.control_root, store.storage_options, claim.uuid, location=claim.location))
    return done.tick


class _Done(BaseModel):
    """What one pass did: the uuids of the tables it read every ref of, and the claims of those it could not read."""

    model_config = ConfigDict(frozen=True)

    tick: CommitReconcileTick
    read: frozenset[str] = frozenset()
    unread: list[LocationClaim] = Field(default_factory=list)


async def _reconcile(ctx: Tick, claims: list[LocationClaim], *, event: str) -> _Done:
    """Announce every committed version past the grace that lineage's feed lacks, on the tables ``claims`` names, and log
    what the pass did as ``event``."""
    request, settings, so, clock = ctx.request, ctx.settings, ctx.storage_options, ctx.clock
    if not commit_ids_of(request).ready:
        return _Done(tick=CommitReconcileTick(skipped=True))
    emitter = app_wire(request, "lineage_emitter", LineageEmitter)
    estate = await estate_namespace(request, settings)
    late_derived = await _watch_released(settings, estate, so)
    try:
        feed = await run_in_threadpool(_feed_location, settings, estate)
    except Exception as exc:  # noqa: BLE001 — a feed this tick cannot read is read by the next; nothing is announced without it
        log.error("commit_reconcile_feed_unreadable", extra={"error": str(exc)[:300]})
        _unreadable.add(1)
        return _Done(tick=CommitReconcileTick(skipped=True, unreadable=1, late_derived=late_derived))
    if feed is None:
        return _Done(tick=CommitReconcileTick(skipped=True, late_derived=late_derived))
    live = await _live_tables(request, settings, claims)
    tables = live.tables
    now = clock().astimezone(UTC)
    tick_pass = _Pass(emitter=emitter, request=request, settings=settings, so=so, on_feed=commit_reconcile.feed_reading(settings, so, feed=feed, now=now))
    total = _Reconciled(unreadable=len(live.unreadable))
    by_uuid = {claim.uuid: claim for claim in claims}
    read: set[str] = set()
    unread = list(live.unreadable)
    for table in tables:
        reconciled = await _reconcile_table(table, tick_pass=tick_pass)
        table_uuid = str(table.uuids.table_uuid)
        if reconciled.unreadable:
            unread.append(by_uuid[table_uuid])
        else:
            read.add(table_uuid)
        total = total.plus(reconciled)
    reannounced, unauthored, unreadable, refused = total.reannounced, total.unauthored, total.unreadable, total.refused
    log.info(
        event,
        extra={
            "tables": len(tables),
            "reannounced": reannounced,
            "unauthored": unauthored,
            "unreadable": unreadable,
            "refused": refused,
            "late_derived": late_derived,
        },
    )
    done = CommitReconcileTick(
        tables=len(tables), reannounced=reannounced, unauthored=unauthored, unreadable=unreadable, refused=refused, late_derived=late_derived
    )
    return _Done(tick=done, read=frozenset(read), unread=unread)


class _Pass(BaseModel):
    """What every table of one tick is reconciled against: the emitter, the request, the store, and the feed as the tick read it."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # The emitter (a protocol) and the request are collaborators pydantic cannot validate.
    emitter: SkipValidation[LineageEmitter]
    request: SkipValidation[Request]
    settings: Settings
    so: StorageOptions
    on_feed: SkipValidation[commit_reconcile.FeedReading]


class _Reconciled(BaseModel):
    """How many versions a reconcile re-announced, found unauthored, could not read, and found refused."""

    model_config = ConfigDict(frozen=True)

    reannounced: int = 0
    unauthored: int = 0
    unreadable: int = 0
    refused: int = 0

    def plus(self, other: _Reconciled) -> _Reconciled:
        """The two counts added."""
        return _Reconciled(
            reannounced=self.reannounced + other.reannounced,
            unauthored=self.unauthored + other.unauthored,
            unreadable=self.unreadable + other.unreadable,
            refused=self.refused + other.refused,
        )


async def _reconcile_table(table: _LiveTable, *, tick_pass: _Pass) -> _Reconciled:
    """Announce every committed version of ``table`` past the grace that the tick's feed lacks, and count what it did."""
    reannounced = unauthored = unreadable = refused = 0
    settings, so = tick_pass.settings, tick_pass.so
    try:
        found = await run_in_threadpool(
            partial(
                commit_reconcile.reconcile_table,
                settings,
                so,
                segments=table.segments,
                location=table.location,
                table_uuid=str(table.uuids.table_uuid),
                on_feed=tick_pass.on_feed,
            )
        )
    except Exception as exc:  # noqa: BLE001 — one table this tick cannot read must not stop the others
        log.error("commit_reconcile_table_failed", extra={"table": table.segments, "error": str(exc)[:300]})
        _unreadable.add(1)
        unreadable += 1
        return _Reconciled(reannounced=reannounced, unauthored=unauthored, unreadable=unreadable)
    if found.unreadable:
        _unreadable.add(len(found.unreadable))
        unreadable += len(found.unreadable)
    for scan in found.scans:
        announced = [await _reannounce(commit, table=table, tick_pass=tick_pass) for commit in scan.missing]
        if scan.unauthored:
            _unauthored.add(len(scan.unauthored))
            log.error("commit_unauthored", extra={"table": table.segments, "versions": list(scan.unauthored), "branch": scan.branch})
        reannounced += announced.count("reannounced")
        unreadable += announced.count("unreadable")
        refused += announced.count("refused")
        unauthored += len(scan.unauthored)
    return _Reconciled(reannounced=reannounced, unauthored=unauthored, unreadable=unreadable, refused=refused)


type _Tally = Literal["reannounced", "pending", "unreadable", "refused"]


async def _reannounce(commit: commit_reconcile.Commit, *, table: _LiveTable, tick_pass: _Pass) -> _Tally:
    """Announce one missing version of ``table`` again by the state of its row, and say how the tick counts it: a version
    this tick cannot open, seal or publish again is counted unreadable and left for the next tick."""
    where = {"table": table.segments, "version": commit.version, "branch": commit.branch}
    try:
        done = await _announce(tick_pass.emitter, request=tick_pass.request, settings=tick_pass.settings, so=tick_pass.so, table=table, commit=commit)
    except Exception as exc:  # noqa: BLE001 — one version this tick cannot announce must not stop the others
        log.error("commit_reannounce_failed", extra={**where, "error": str(exc)[:300]}, exc_info=exc)
        _unreadable.add(1)
        return "unreadable"
    match done.outcome:
        case Reannounced.PENDING:
            return "pending"
        case Reannounced.REFUSED:
            _refused.add(1)
            log.warning("commit_reannounce_refused", extra={**where, "operation": commit.operation})
            return "refused"
        case Reannounced.UNSENT:
            log.error("commit_reannounce_failed", extra={**where, "error": said(done.failure) if done.failure else ""}, exc_info=done.failure)
            _unreadable.add(1)
            return "unreadable"
        case Reannounced.WRITTEN | Reannounced.RESENT:
            _reannounced.add(1, {"lance.catalog.operation": commit.operation})
            log.warning("commit_reannounced", extra={**where, "operation": commit.operation, "outcome": done.outcome.value})
            audit(
                AuditAction.COMMIT_VERSION_ANNOUNCED,
                AuditOutcome.SUCCESS,
                subject=commit.author,
                **about_table(fga_ids.canonical_object_id(table.segments), table.uuids.table_uuid),
                version=commit.version,
                operation=commit.operation,
                branch=commit.branch,
            )
            return "reannounced"


async def _watch_released(settings: Settings, estate: LanceNamespace, so: StorageOptions) -> int:
    """List and count every late derived table of a released erasure obligation; how many were new this tick."""
    provenance = estate if settings.provenance_namespace else None
    try:
        found = await run_in_threadpool(erasure_derived.watch_released, settings, provenance, so)
    except Exception as exc:  # noqa: BLE001 — a watch this tick cannot read is read by the next; the announcing goes on
        log.error("erasure_late_derived_unread", extra={"error": str(exc)[:300]})
        _late_derived_unwatched.add(1)
        return 0
    for late in found:
        _late_derived.add(len(late.tables))
        log.error("erasure_late_derived", extra={"obligation": late.obligation_id, "tables": late.tables})
    return sum(len(late.tables) for late in found)
