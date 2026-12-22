"""The timers that announce committed versions whose announcement was lost.

A crash between a commit and the transaction that records it leaves a version nobody was told about. `tick` reads the
tables a request filed a commit for. `walk` reads every table, less often, since a commit made without the catalog files
nothing. The event id is derived from the commit, so a follower that receives an announcement twice counts it once.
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
from catalog.core.lineage_emit import LineageEmitter, OriginatorBoundEmitter, UnsignedMarkerError, WrittenCommit, run_inputs, seal_write_event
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
    description="Committed versions the catalog had no record of announcing and has now announced, by operation. A pipeline "
    "following the commit feed was not told of them until now.",
)
_unreadable = _meter.create_counter(
    "catalog.commit_reconcile.unreadable",
    unit="{read}",
    description="Reads and announcements the commit reconciler could not make: a table, the version log of a branch, a "
    "table's recorded commits, or one unannounced version. Lost announcements there wait until a later run succeeds.",
)
_late_derived = _meter.create_counter(
    "catalog.erasure.late_derived",
    unit="{table}",
    description="Tables found to derive from the table of a released erasure obligation, written before the release. The "
    "erased subject's data may be in them, and each needs an erasure obligation of its own.",
)
_late_derived_unwatched = _meter.create_counter(
    "catalog.erasure.late_derived_unwatched",
    unit="{tick}",
    description="Runs that could not look for tables derived from a released erasure obligation's table. None is found until a run can.",
)
_refused = _meter.create_counter(
    "catalog.commit_reconcile.refused",
    unit="{commit}",
    description="Committed versions with no recorded provenance whose event was refused for good. Nothing is published "
    "again; each is listed at `GET /management/v1/events-owed/refused`, to be asked for again or ended.",
)
_unauthored = _meter.create_counter(
    "catalog.commit_reconcile.unauthored",
    unit="{commit}",
    description="Committed versions the catalog recorded no author for, because they were committed without it. They are not "
    "announced, since an announcement names who made the commit.",
)


def create_series() -> None:
    """Create the series of each unlabelled counter at 0, so that an alert on an increase sees the first count."""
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
    unreadable: list[TableRow] = Field(default_factory=list)


async def _live_tables(request: Request, settings: Settings, rows: list[TableRow]) -> _LiveTables:
    """The tables of `rows` that can be read now, and the rows whose describe failed.

    A row in the trash is skipped, and so is one whose name leads to another location while a rename or a drop is under way.
    """
    live = _LiveTables()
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
            # The warehouse is deactivated. It takes no commits, and its tables are read again once it is active.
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
    """A table that has commit filings."""

    model_config = ConfigDict(frozen=True)

    pending: commit_rows.PendingTable
    #: The table's row, or `None` when the table is no longer at the location its filings name.
    row: TableRow | None


async def _filed(database: Database, *, lapse: timedelta) -> list[_Filed]:
    """Every table that has commit filings, with its row.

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
    """Announce `commit` for the author the catalog recorded, in the trace of the request that made it.

    Answers `PENDING` when nothing is sent: the relay still owes the event, emission is off, or nobody authenticated the
    write and the catalog signs its events.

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
        # The transaction records only the inputs' names, so each is resolved to the table that has the name now.
        inputs=run_inputs(commit.run, judged=None),
        run=commit.run,
        commits_rows=commit.commits_rows,
        event_time=commit.committed_at,
        # The event id is derived from it, so this is the id the lost announcement had.
        transaction_uuid=commit.transaction_uuid,
    )
    named = OriginatorBoundEmitter(inner=emitter, originator=commit.originator)
    with continuing(commit.traceparent):
        try:
            sealed = await seal_write_event(named, written, uuids=ObjectUuids(request, settings, resolver=Resolver(request, settings)))
        except UnsignedMarkerError:
            sealed = None
        if sealed is None or publisher is None:
            return Reannouncement(outcome=Reannounced.PENDING)
        owed = OwedEvent(event_id=sealed.envelope.id, topic="lineage", body=owed_body(sealed.envelope))
        return await publisher.reannounce(owed, sealed.commit)


async def tick(ctx: Tick) -> CommitReconcileTick:
    """Announce the unannounced versions of every table a request filed a commit for.

    A lapsed filing is removed only when every branch of its table was read, or when the table is no longer at the location
    it names. A table that could not be read keeps its filings, so a later tick looks at it again.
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
    """The age at which a filing may be removed: past it, its commit has landed or never will, and the grace is over."""
    return request_lease.LEASE + timedelta(seconds=settings.commit_reconcile_grace_seconds)


async def walk(ctx: Tick) -> CommitReconcileTick:
    """Announce the unannounced versions of every table, and count those committed without the catalog.

    A table that could not be read is filed for `tick`, which tries again sooner than the next walk.
    """
    database = app_wire(ctx.request, "database", Database)
    async with database.reading() as session:
        rows = await table_rows.every_table(session)
    done = await _reconcile(ctx, rows, event="commit_walk")
    # Without the tick, nothing would ever remove the filing.
    if ctx.settings.commit_reconcile_period_seconds:
        for row in done.unread:
            # One transaction for each row: locking several at once could deadlock with a delete.
            async with database.writing() as session:
                await _file_unread(session, row, root=ctx.settings.root)
    return done.tick


async def _file_unread(session: AsyncSession, row: TableRow, *, root: str) -> None:
    """File the table of `row` for the tick, if the row still exists."""
    if await hold_standing(session, UUID(row.uuid)):
        await commit_rows.file_pending(session, row.uuid, location=key_uri(store_of(root), row.path))


class _Done(BaseModel):
    """What one pass did."""

    model_config = ConfigDict(frozen=True)

    tick: CommitReconcileTick
    #: The uuids of the tables whose every branch was read.
    read: frozenset[str] = frozenset()
    unread: list[TableRow] = Field(default_factory=list)


async def _reconcile(ctx: Tick, rows: list[TableRow], *, event: str) -> _Done:
    """Announce the unannounced versions of the tables of `rows`, and log what was done under the name `event`."""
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
    """What one pass uses for every table."""

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    emitter: SkipValidation[LineageEmitter]
    request: SkipValidation[Request]
    settings: Settings
    so: StorageOptions
    database: SkipValidation[Database]
    now: datetime


class _Reconciled(BaseModel):
    """The counts of one or more tables."""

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
    """Whether `table` was dropped, moved or is being deregistered since the pass found it, which explains a failed read.

    `False` when the database does not answer, so the failure is counted.
    """
    table_uuid = str(table.uuids.table_uuid)
    try:
        async with database.reading() as session:
            row = (await table_rows.of_uuids(session, [table_uuid])).get(table_uuid)
    except ServiceUnavailableError:
        return False
    return row is None or row.dropped or row.path != claimed_path(table.location) or row.owed_step == "deregister"


async def _reconcile_table(table: _LiveTable, *, tick_pass: _Pass) -> _Reconciled:
    """Announce the unannounced versions of `table`, and count them."""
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
    """Announce one version of `table`, and say how it counts. One that fails is `unreadable`, and the next run tries again."""
    where = {"table": table.segments, "version": commit.version, "branch": commit.branch}
    try:
        done = await _announce(tick_pass.emitter, request=tick_pass.request, settings=tick_pass.settings, so=tick_pass.so, table=table, commit=commit)
    except Exception as exc:  # one version this tick cannot announce must not stop the others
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
    """List on each released erasure obligation the derived tables found since; how many are new.

    A table is one of these when it derives from the erased table and was written before the release (ADR 0183 §5).
    """
    try:
        found = await run_in_threadpool(erasure_derived.watch_released, settings, app_wire(request, "database", Database), so)
    except Exception as exc:  # noqa: BLE001 — a watch this tick cannot read is read by the next; the announcing goes on
        log.error("erasure_late_derived_unread", extra={"error_type": type(exc).__name__})
        _late_derived_unwatched.add(1)
        return 0
    for late in found:
        _late_derived.add(len(late.tables))
        log.error("erasure_late_derived", extra={"obligation": late.obligation_id, "tables": late.tables})
    return sum(len(late.tables) for late in found)
