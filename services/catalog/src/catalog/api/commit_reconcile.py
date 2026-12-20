"""The tick that announces every committed version the catalog holds no record of announcing: the commit is the outbox
([[LH-497]]).

A write is announced after its commit, as a row the catalog owes the bus (`catalog.services.owed_lineage`), written in
one transaction with the commit's provenance (`catalog.services.provenance`, ADR 0231), and a crash between the commit
and that transaction loses the announcement while the version stays committed, so a pipeline following the commit feed
(``GET /management/v1/commit-events``) never starts its next hop. This tick finds such a version from the table's own
version log, judged against the commits the catalog recorded (`catalog.services.commit_reconcile`), and seals it as the
catalog announced it the first time: the same event, under the run id derived from the commit, signed by the catalog for
the author it recorded authorizing the commit (ADR 0187). Its event id is the one the commit's own row holds or would
hold, and the tick announces it by that row's state (`catalog.services.owed_publisher.OwedPublisher.reannounce`), a path
no door takes, recording its provenance in the same transaction:

* no row: one is written owed and published, as a door does; counted and audited as re-announced once the bus took it,
  and left to the relay, uncounted, where it did not;
* a row owed: the relay sends it, so the tick does nothing, and neither counts, logs nor audits it;
* a row sent with no provenance recorded beside it: its stored body is published again, which the stream stores again
  outside its duplicate window and a follower identifies by its id; counted and audited as re-announced only when the bus
  took it, and as unreadable otherwise;
* a row refused: nothing is published; counted on ``catalog.commit_reconcile.refused``, an operator's to ask for again
  or end at the refused events door, and never audited as announced.

A commit the catalog recorded is announced, whatever the bus did with its event since: an event the relay refused is
the refused events door's and its alert's, never a version to announce again every tick. An event the catalog sends
unsigned by design (a write nobody authenticated, while it signs) is never written as a row; its provenance is recorded
all the same, so the tick does not announce it again either.

Each find is counted on ``catalog.commit_reconcile.reannounced``, each version the catalog recorded no author for on
``catalog.commit_reconcile.unauthored``, and each ref whose log could not be read on ``catalog.commit_reconcile.unreadable``,
as is each table the store did not describe, and each table whose recorded commits the database did not answer; each
pages (`deploy/alerting/rules.yml`). A table that left while the pass read it (its row gone, dropped, or owing the
deregister its warehouse's delete makes before it purges the bytes) is no read the pass failed to make, and is not counted.

The same tick watches every released erasure obligation for a late derived table (ADR 0183 §5,
`catalog.services.erasure_derived.watch_released`): a table derived from the erased one, written before the release and
found only since, is listed on the obligation and counted on ``catalog.erasure.late_derived``, which pages, and a watch
that could not read what it judges counts ``catalog.erasure.late_derived_unwatched``, which pages too.

THE TICK READS THE TABLES A DOOR FILED A COMMIT FOR, and no other ([[XC-204]]). Every door files a row of
``rask.commit_pending`` before a commit it announces can land (`catalog.services.commit_rows.file_pending`), so a table no
filing names took no commit since the tick last looked and costs it nothing: one query of the filings, then the tables
they name. A filing is removed once it is older than a door's lease and the grace together, on the database's clock, by
a tick that read its table, or once no row holds the table at the location it names; the table's ending deletes its
filings with its row. A version committed past
every door files no entry, so a second timer walks every table's row (:func:`walk`), at a period of its own: it is
what counts a version no door made, and what finds a lost announcement should an entry ever be lost.

Both run on the catalog's own timers (`catalog.api.timers`), once a window whatever the replica count. A tick that
overlaps another all the same (one that outlasts its window) announces a found version twice under the one event id the
derived run id gives it, which a follower identifies once; a mark one writes lower than another's costs a re-read, never a skipped version.

The id is the one the door announced only when the door and the tick derive it alike: from the commit's table, ref,
version and transaction uuid (`catalog.core.commit_ids`). Two cases announce one commit under a second id, each named in
docs/COMMIT-EVENTS.md § Run ids across releases: a commit a release before the transaction uuid joined the derivation
announced, whose record of announcement was lost and which this tick finds after the upgrade (within the grace and a
period of the deploy), and a commit whose door could not read its transaction back (``transaction_unread``) and so
announced it under a fresh id.
"""

import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Literal
from uuid import UUID

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import DescribeTableRequest, NamespaceNotFoundError, PermissionDeniedError, ServiceUnavailableError, TableNotFoundError
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, Field, SkipValidation
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.dependencies import ObjectUuids, Resolver, app_wire, declared_base_judge, namespace_for_table
from catalog.api.signing_gate import commit_ids_of
from catalog.api.ticks import Tick
from catalog.core import native
from catalog.core.config import Settings
from catalog.core.lineage_emit import LineageEmitter, UnsignedMarkerError, WrittenCommit, run_inputs, seal_write_event
from catalog.services import commit_reconcile, commit_rows, erasure_derived, request_lease
from catalog.services.events_owed import OwedEvent
from catalog.services.owed_publisher import OwedPublisher, Reannounced, Reannouncement, said
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.events.owed_rows import owed_body
from lakehouse.governed import fga_ids
from lakehouse.governed.audit import AuditAction, AuditOutcome, about_table, audit
from lakehouse.lancekit.base_refs import decoded_path, key_uri, store_of
from lakehouse.process.correlation import continuing
from lakehouse.records import table_rows
from lakehouse.records.governed_objects import hold_standing
from lakehouse.records.table_rows import TableRow, claimed_path
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

_meter = metrics.get_meter("lance.catalog")
_reannounced = _meter.create_counter(
    "catalog.commit_reconcile.reannounced",
    unit="{commit}",
    description="Committed versions the catalog held no record of announcing past the grace, announced again from the "
    "version log ([[LH-497]]), by operation: one whose row was never written, written now and published, or one whose row "
    "was sent with no provenance recorded beside it, published again and taken by the bus. A pipeline following the "
    "commit feed was not told until now.",
)
_unreadable = _meter.create_counter(
    "catalog.commit_reconcile.unreadable",
    unit="{read}",
    description="Reads and re-announcements the commit reconciler could not make: a table ref's version log past a point "
    "(the ref keeps its mark, and every lost announcement after it waits until it is read), a describe of a table it holds a row for "
    "or its recorded commits in the catalog's database (nothing is announced for that table until they are read), or a missing version "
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
    description="Ticks whose watch for late derived tables could not read the obligations, the provenance rows "
    "or a table's row (ADR 0183): until it can, no late derived table is found.",
)
_refused = _meter.create_counter(
    "catalog.commit_reconcile.refused",
    unit="{commit}",
    description="Committed versions the catalog held no provenance of whose announcement's row the relay refused for good: nothing is published "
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
    """A table a row names, as its name still describes it."""

    segments: list[str]
    location: str
    uuids: DatasetUuids


class _LiveTables(BaseModel):
    """The tables a tick reads, and the rows naming one it could not describe."""

    tables: list[_LiveTable] = Field(default_factory=list)
    #: Rows whose table the store did not describe: their versions are not read this tick, so nothing is announced for them.
    unreadable: list[TableRow] = Field(default_factory=list)


async def _live_tables(request: Request, settings: Settings, rows: list[TableRow]) -> _LiveTables:
    """The tables ``rows`` name, each whose name still describes to the row's location.

    The rows, not a walk of the names: every table the catalog makes or registers holds one (ADR 0173 §6), across every
    warehouse, and it records the table's uuid. A row in the trash, or one whose name no longer describes to it (a rename
    or a drop in flight), names no live table this tick. A describe that failed otherwise is no answer about the name, so
    it is logged with its cause and counted, as an unreadable ref is.
    """
    live = _LiveTables()
    # One reading of each namespace for the tick, as a request keeps one for itself.
    uuids = ObjectUuids(request, settings, resolver=Resolver(request, settings))
    for row in rows:
        if row.dropped:
            continue
        try:
            ns = await namespace_for_table(request, settings, row.segments)
            described = await run_in_threadpool(native.call, ns, "describe_table", DescribeTableRequest(id=row.segments))
        except TableNotFoundError, NamespaceNotFoundError:
            continue
        except PermissionDeniedError:
            # The table's warehouse is deactivated (the resolver's quarantine): no door commits to it, so nothing is owed
            # until it is active again, when its marks are read from where they stand.
            continue
        except Exception as exc:  # noqa: BLE001 — a table this tick cannot reach is reached by the next; the others go on
            log.error("commit_reconcile_table_unreadable", extra={"table": row.name, "error": str(exc)[:300]})
            _unreadable.add(1)
            live.unreadable.append(row)
            continue
        location = str(described.location or "")
        if decoded_path(location) != row.path:
            continue
        namespace_uuid = await uuids.namespace(row.segments[:-1]) if len(row.segments) > 1 else None
        live.tables.append(
            _LiveTable(
                segments=row.segments,
                location=location,
                uuids=DatasetUuids(table_uuid=row.uuid, namespace_uuid=namespace_uuid.object_uuid if namespace_uuid is not None else None),
            )
        )
    return live


class _Filed(BaseModel):
    """One table filings name, beside what the row holding the location they name says of it now."""

    model_config = ConfigDict(frozen=True)

    pending: commit_rows.PendingTable
    #: The row that still holds the location for the table; ``None`` when no row holds it for the table.
    row: TableRow | None


async def _filed(database: Database, *, lapse: timedelta) -> list[_Filed]:
    """Every table a filing names, beside the row holding the location its filings name, read in one transaction.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    async with database.reading() as session:
        pending = await commit_rows.pending_tables(session, lapse=lapse)
        holding = await table_rows.at_keys(session, {claimed_path(table.location) for table in pending})
    filed: list[_Filed] = []
    for table in pending:
        held = holding.get(claimed_path(table.location))
        filed.append(_Filed(pending=table, row=held if held is not None and held.uuid == table.table_uuid else None))
    return filed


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
        # Only the names the version's transaction recorded: no door judged them here, so each is resolved as it is now.
        inputs=run_inputs(commit.run, judged=None),
        run=commit.run,
        commits_rows=commit.commits_rows,
        event_time=commit.committed_at,
        # The transaction the door read back too, so the re-announcement carries the id the door's announcement did.
        transaction_uuid=commit.transaction_uuid,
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
    """Announce every committed version past the grace the catalog has no record of announcing, on each table a door filed
    a commit for.

    A table's lapsed entries are removed only by a pass that read every ref of it, or once no row holds the table: one
    this pass did not read (its store did not answer, its warehouse is deactivated, it is in the trash, a rename is in
    flight) keeps them, so the tick after it is readable again looks for what it holds.
    """
    database = app_wire(ctx.request, "database", Database)
    filed = await _filed(database, lapse=_lapse(ctx.settings))
    done = await _reconcile(ctx, [table.row for table in filed if table.row is not None], event="commit_reconcile_tick")
    settled = [table for table in filed if table.row is None or table.pending.table_uuid in done.read]
    lapsed = [filing for table in settled for filing in table.pending.lapsed]
    if lapsed:
        async with database.writing() as session:
            await commit_rows.settle_pending(session, lapsed)
    return done.tick


def _lapse(settings: Settings) -> timedelta:
    """How long a filing stands before a pass that read its table removes it: a door's lease and the grace."""
    return request_lease.LEASE + timedelta(seconds=settings.commit_reconcile_grace_seconds)


async def walk(ctx: Tick) -> CommitReconcileTick:
    """Announce every committed version past the grace the catalog has no record of announcing, on every table the catalog
    holds a row for, and
    count each version no door made.

    A table the walk could not read is filed (:func:`commit_rows.file_pending`), so the tick reads it again within its
    own period and a table that stays unreadable keeps counting, rather than waiting a walk's period for each try.
    """
    database = app_wire(ctx.request, "database", Database)
    async with database.reading() as session:
        rows = await table_rows.every_table(session)
    done = await _reconcile(ctx, rows, event="commit_walk")
    # Only where the tick runs to read the filing and remove it.
    if ctx.settings.commit_reconcile_period_seconds:
        for row in done.unread:
            # One transaction a row, so the walk holds one table's row at a time and never several in an order another
            # transaction's deletes could cross.
            async with database.writing() as session:
                await _file_unread(session, row, root=ctx.settings.root)
    return done.tick


async def _file_unread(session: AsyncSession, row: TableRow, *, root: str) -> None:
    """File the table of ``row`` while its row still stands, for the tick to read it again."""
    if await hold_standing(session, UUID(row.uuid)):
        await commit_rows.file_pending(session, row.uuid, location=key_uri(store_of(root), row.path))


class _Done(BaseModel):
    """What one pass did: the uuids of the tables it read every ref of, and the rows of those it could not read."""

    model_config = ConfigDict(frozen=True)

    tick: CommitReconcileTick
    read: frozenset[str] = frozenset()
    unread: list[TableRow] = Field(default_factory=list)


async def _reconcile(ctx: Tick, rows: list[TableRow], *, event: str) -> _Done:
    """Announce every committed version past the grace the catalog has no record of announcing, on the tables ``rows``
    hold rows for, and log
    what the pass did as ``event``."""
    request, settings, so, clock = ctx.request, ctx.settings, ctx.storage_options, ctx.clock
    if not commit_ids_of(request).ready:
        return _Done(tick=CommitReconcileTick(skipped=True))
    emitter = app_wire(request, "lineage_emitter", LineageEmitter)
    late_derived = await _watch_released(request, settings, so)
    live = await _live_tables(request, settings, rows)
    tables = live.tables
    now = clock().astimezone(UTC)
    database = app_wire(request, "database", Database)
    tick_pass = _Pass(emitter=emitter, request=request, settings=settings, so=so, database=database, now=now)
    total = _Reconciled(unreadable=len(live.unreadable))
    by_uuid = {row.uuid: row for row in rows}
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
    """What every table of one tick is reconciled with: the emitter, the request, the store, the catalog's database whose
    records of each table's commits it judges a version announced by, and the time the tick judges its window from."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # The emitter (a protocol), the request and the database are collaborators pydantic cannot validate.
    emitter: SkipValidation[LineageEmitter]
    request: SkipValidation[Request]
    settings: Settings
    so: StorageOptions
    database: SkipValidation[Database]
    now: datetime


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


async def _left(table: _LiveTable, *, database: Database) -> bool:
    """Whether ``table`` left after the pass found it live: its row is gone, dropped, holds another location, or owes the
    deregister a door or its warehouse's delete is making, which removes its bytes. A read that failed on a table that
    left is no read the pass failed to make; one whose row the database did not answer is counted as one."""
    table_uuid = str(table.uuids.table_uuid)
    try:
        async with database.reading() as session:
            row = (await table_rows.of_uuids(session, [table_uuid])).get(table_uuid)
    except ServiceUnavailableError:
        return False
    return row is None or row.dropped or row.path != claimed_path(table.location) or row.owed_step == "deregister"


async def _reconcile_table(table: _LiveTable, *, tick_pass: _Pass) -> _Reconciled:
    """Announce every committed version of ``table`` past the grace the catalog has no record of announcing, and count
    what it did."""
    reannounced = unauthored = unreadable = refused = 0
    settings, so = tick_pass.settings, tick_pass.so
    table_uuid = str(table.uuids.table_uuid)
    try:
        found = await run_in_threadpool(
            partial(
                commit_reconcile.reconcile_table,
                settings,
                so,
                segments=table.segments,
                location=table.location,
                table_uuid=table_uuid,
                recorded=commit_reconcile.recorded_commits(settings, tick_pass.database, table_uuid=table_uuid, now=tick_pass.now),
                database=tick_pass.database,
            )
        )
    except Exception as exc:  # noqa: BLE001 — one table this tick cannot read must not stop the others
        if await _left(table, database=tick_pass.database):
            log.info("commit_reconcile_table_left", extra={"table": table.segments, "error": str(exc)[:300]})
            return _Reconciled()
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


async def _watch_released(request: Request, settings: Settings, so: StorageOptions) -> int:
    """List and count every late derived table of a released erasure obligation; how many were new this tick."""
    try:
        found = await run_in_threadpool(erasure_derived.watch_released, settings, app_wire(request, "database", Database), so)
    except Exception as exc:  # noqa: BLE001 — a watch this tick cannot read is read by the next; the announcing goes on
        log.error("erasure_late_derived_unread", extra={"error": str(exc)[:300]})
        _late_derived_unwatched.add(1)
        return 0
    for late in found:
        _late_derived.add(len(late.tables))
        log.error("erasure_late_derived", extra={"obligation": late.obligation_id, "tables": late.tables})
    return sum(len(late.tables) for late in found)
