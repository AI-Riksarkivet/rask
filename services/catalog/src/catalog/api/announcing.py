"""Files the events of a change before the change is made, so that a request that stops half way still gets them sent.

`Announcer.announcing` commits each event as an `intended` row, with evidence of the change (ADR 0205). After the change
the request marks the rows owed and publishes them. The relay settles what a stopped request left: a row is marked owed
if the evidence shows that its change landed, and deleted if not. The rows one request files together are a filing.
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Final, Literal
from uuid import UUID, uuid7

from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, InternalError, LanceNamespaceError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.authz import decisions, object_grants, objects
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep, FgaClientDep, Resolver, ResolverDep, SettingsDep, app_wire, originator_hint
from catalog.core import table_objects
from catalog.core.config import Settings, shared_lance_session
from catalog.core.lineage_emit import EmitFields, LineageEmitter, UnsignedMarkerError
from catalog.core.version_retention import recorded_branch
from catalog.schemas import RoleRecord
from catalog.services import announcement_intents, events_owed, principals, projects, request_lease, roles, subject_tuples, warehouses
from catalog.services.announcement_intents import (
    Announcement,
    ControlMessage,
    Evidence,
    Filed,
    LineageMarker,
    NameResolves,
    NamespaceCreated,
    NamespaceResolves,
    PrincipalRecorded,
    ProjectGone,
    ProjectStands,
    RefAt,
    RoleEnded,
    TrashedUnder,
    TupleGone,
    TupleHeld,
    Unregistered,
    WarehouseEnded,
)
from catalog.services.events_owed import FiledEvent, FilingCursor, OwedEvent
from catalog.services.owed_control import CatalogControl, ControlEventUnsignedError
from catalog.services.owed_publisher import OwedPublisher, bounded
from catalog.services.table_claims import ResolvedTable
from catalog.services.tables import versions
from lakehouse.database import Database
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.events.owed_rows import owed_body
from lakehouse.events.signing import CanonError
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.signing_key import SigningKeyUnavailableError
from lakehouse.lancekit.absence import reads_as_absent
from lakehouse.lancekit.lance_session import open_dataset
from lakehouse.records import table_rows, trash, warehouse_records
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

_meter = metrics.get_meter("lance.catalog")
_left_standing = _meter.create_counter(
    "catalog.events_owed.filings_left",
    unit="{filing}",
    description="Sets of events a stopped request left that could not be settled yet, by reason: `at_work` (another request "
    "is changing the object) or `failed` (an error, logged as `event_owed_filing_unjudged`).",
)
_unreadable = _meter.create_counter(
    "catalog.events_owed.filings_unreadable",
    unit="{filing}",
    description="Sets of events a stopped request left that were deleted unsent because this version of the catalog cannot "
    "read them. Each is logged as `event_owed_filing_unreadable`.",
)

#: Stands for a marker that is sent after the change and filed nowhere, because the catalog leaves it unsigned.
DIRECT = sentinel("DIRECT")
type Direct = DIRECT

#: Most filings one pass of the relay judges.
FILINGS_PER_PASS = 200


def create_series() -> None:
    """Create each reason's series at 0, so the first of each is an increase."""
    for reason in ("at_work", "failed"):
        _left_standing.add(0, {"lance.catalog.reason": reason})
    _unreadable.add(0)


type GrantAction = Literal["grant_added", "grant_revoked"]
#: A tuple's object, relation and user.
type TupleKey = tuple[str, str, str]


class FilingsSettled(BaseModel):
    """What one pass over old filings did.

    `judged`, `left` and `unreadable` count filings, `unlanded` counts deleted events, and `owed` holds the events marked
    owed.
    """

    model_config = ConfigDict(frozen=True)

    judged: int = 0
    unlanded: int = 0
    left: int = 0
    unreadable: int = 0
    owed: list[OwedEvent] = []
    #: Where the next pass starts, or `None` to start from the oldest again.
    next: FilingCursor | None = None
    #: The pass stopped at an outage.
    interrupted: bool = False


#: Steps the catalog may still undo when their request stopped, so a name that resolves now may not stay.
_UNDONE_BY_THE_CATALOG: Final = frozenset({"create", "register", "rename", "undrop"})


class DropAtWorkError(Exception):
    """A request is still changing the object, so whether the filed change landed cannot be told yet."""


class LocationUnreadError(ServiceUnavailableError):
    """The store did not answer for one table's location.

    A request answers 503. The relay leaves the one filing and goes on, because the fault may be of that bucket alone.
    """


class _Read(BaseModel):
    """One filing's rows, and the age of the oldest."""

    model_config = ConfigDict(frozen=True)

    filing: UUID
    rows: list[tuple[FiledEvent, Filed]]
    age_seconds: float


def _read_filings(rows: Iterable[FiledEvent]) -> tuple[list[_Read], list[tuple[UUID, float]]]:
    """Group `rows` by filing, and list apart, with its age, each filing that holds a row this code cannot read."""
    grouped: dict[UUID, list[FiledEvent]] = {}
    for row in rows:
        grouped.setdefault(row.filing, []).append(row)
    read: list[_Read] = []
    unread: list[tuple[UUID, float]] = []
    for filing, held in grouped.items():
        age = max(row.age_seconds for row in held)
        try:
            read.append(_Read(filing=filing, rows=[(row, Filed.model_validate(row.evidence)) for row in held], age_seconds=age))
        except ValidationError:
            unread.append((filing, age))
    return read, unread


def _event_time_of(row: FiledEvent) -> str | None:
    """The `eventTime` of a lineage marker, which its run id is derived from, or `None` for a control event."""
    if row.event.topic != "lineage":
        return None
    try:
        time = CloudEvent.model_validate_json(row.event.body).data.get("eventTime")
    except ValidationError:
        return None
    return time if isinstance(time, str) else None


class Announcer:
    """Files, judges and sends the events of one request's changes."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: OpenFgaClient | None,
        database: Database,
        resolver: Resolver,
        control: CatalogControl,
        lineage: LineageEmitter,
        originator: str | None,
        publisher: OwedPublisher | None = None,
    ) -> None:
        self._settings = settings
        self._publisher = publisher
        self._client = client
        self._database = database
        self._resolver = resolver
        self._control = control
        self._lineage = lineage
        self._originator = originator

    @property
    def database(self) -> Database:
        """The catalog's database, which holds the filings."""
        return self._database

    @property
    def originator(self) -> str | None:
        """The person this request says it acts for. A claim, never proof of anything."""
        return self._originator

    def marker(
        self,
        segments: list[str],
        *,
        author: str | None,
        operation: str,
        uuids: DatasetUuids,
        source_uri: str | None = None,
        renamed_from: list[str] | None = None,
    ) -> LineageMarker:
        """Build a lineage event of a change to a table's life, timed now."""
        return LineageMarker(
            segments=segments,
            author=author,
            operation=operation,
            uuids=uuids,
            source_uri=source_uri,
            renamed_from=renamed_from,
            originator=self._originator,
            event_time=datetime.now(UTC).isoformat(),
        )

    @asynccontextmanager
    async def announcing(self, *, door: str, target: str, announcements: Sequence[Announcement]) -> AsyncGenerator[Filing]:
        """File `announcements` before the block changes `target`, and yield the filing to send them through.

        When the block returns, the events it neither tried to send nor left to the relay are deleted. When it raises, all
        stay for the relay to settle.

        Filings that stopped requests left on `target` are settled first. An event of the same change for the same caller,
        filed by an earlier request, is filed again under the same id, so that a retry announces the change once.

        Raises:
            ServiceUnavailableError: The store, OpenFGA or the database did not answer. Nothing was changed.
            ControlEventUnsignedError: An event cannot be signed. Nothing was changed.
            ConcurrentModificationError: An earlier change of `target` is not settled yet. Nothing was changed.
        """
        filing_id = uuid7()
        if not announcements:
            yield Filing(self, filing_id, reused={}, filed={}, ended=frozenset())
            return
        async with self._database.reading() as session:
            earlier = await events_owed.filed_on(session, target)
        reused, left = await self._take_over(earlier, wanted={announcement_intents.identity(a) for a in announcements})
        ended: set[str] = set()
        for filing, landed in left:
            await self.publish(*await self._settled(filing, landed))
            ended |= {row.event.event_id for row, _ in filing.rows} - set(landed)
        filed_now = [_as_filed(a, reused) for a in announcements]
        rows: list[tuple[OwedEvent, dict[str, object]]] = []
        filed: dict[str, _FiledAs] = {}
        for announcement in filed_now:
            key = announcement_intents.identity(announcement)
            filed[key], row = await self._filed_row(announcement, door=door, target=target, key=key)
            if row is not None:
                rows.append(row)
        async with self._database.filing() as session:
            await events_owed.intend(session, filing_id, rows)
        sending = Filing(self, filing_id, reused=reused, filed=filed, ended=frozenset(ended))
        yield sending
        if not (untried := sending.untried()):
            return
        try:
            async with self._database.writing() as session:
                await events_owed.delete_filing(session, filing_id, event_ids=untried)
        except Exception as exc:  # noqa: BLE001 — the change is made, and the relay settles what is left
            log.warning("event_owed_filing_unsettled", extra={"filing": str(filing_id), "error": bounded(f"{type(exc).__name__}: {exc}")})

    async def _filed_row(self, announcement: Announcement, *, door: str, target: str, key: str) -> tuple[_FiledAs, tuple[OwedEvent, dict[str, object]] | None]:
        """How `announcement` is filed, and the row to write for it, if any.

        Raises:
            ControlEventUnsignedError: It cannot be signed.
        """
        sealed = await self._seal(announcement, naming=True)
        if sealed is None and isinstance(announcement.message, ControlMessage):
            # Control events are off. The row is still filed, because judging it finishes what a stopped request left, such
            # as a new namespace's `child` edge. It is then deleted unsent.
            event = announcement.message.event
            silent = OwedEvent(event_id=event.event_id, topic="control", body=event.model_dump_json())
            filed = Filed(door=door, target=target, identity=key, evidence=announcement.evidence, silent=True)
            return _FiledAs(announcement=announcement, event=None, silent=silent.event_id), (silent, {**filed.model_dump(mode="json")})
        as_filed = _FiledAs(announcement=announcement, event=sealed if isinstance(sealed, OwedEvent) else None, direct=sealed is DIRECT)
        if not isinstance(sealed, OwedEvent):
            return as_filed, None
        filed = Filed(door=door, target=target, identity=key, evidence=announcement.evidence)
        return as_filed, (sealed, {**filed.model_dump(mode="json")})

    async def _seal(self, announcement: Announcement, *, naming: bool) -> OwedEvent | Direct | None:
        """Sign and envelope the announcement's message.

        `None` when events of its kind are off. `DIRECT` for a marker the catalog leaves unsigned: the relay would refuse
        its row. `naming` looks up the uuids a control event names, which reads the store, so never in a transaction.

        Raises:
            ControlEventUnsignedError: It cannot be signed.
        """
        message = announcement.message
        if isinstance(message, ControlMessage):
            return self._control.seal(await self._control.named(message.event) if naming else message.event)
        try:
            envelope = await seal_marker(self._lineage, message)
        except UnsignedMarkerError:
            return DIRECT
        except (SigningKeyUnavailableError, CanonError) as exc:
            raise ControlEventUnsignedError(
                f"the catalog cannot sign the {message.operation} marker this change announces, so nothing was changed; retry"
            ) from exc
        return None if envelope is None else OwedEvent(event_id=envelope.id, topic="lineage", body=owed_body(envelope))

    async def _take_over(self, earlier: list[FiledEvent], *, wanted: set[str]) -> tuple[dict[str, FiledEvent], list[tuple[_Read, list[str]]]]:
        """Find what `earlier` requests filed on this object.

        Returns the oldest row of each identity in `wanted`, to be reused, and each filing past its lease with the ids of
        its events that landed. A filing inside its lease is not judged, since its request may still be running.

        Raises:
            ConcurrentModificationError: A filing past its lease cannot be judged yet.
        """
        filings, _unread = _read_filings(earlier)
        reused: dict[str, FiledEvent] = {}
        left: list[tuple[_Read, list[str]]] = []
        lease = announcement_intents.LEASE.total_seconds()
        for filing in filings:
            for row, filed in filing.rows:
                if filed.identity in wanted:
                    reused.setdefault(filed.identity, row)
            if filing.age_seconds < lease:
                continue
            try:
                left.append((filing, await self._landed_ids(filing)))
            except DropAtWorkError as at_work:
                # Going on could hide the earlier change: an undrop now could restore a table before its drop is announced,
                # and the drop never would be.
                raise ConcurrentModificationError(f"{at_work}; retry once it has settled") from at_work
        return reused, left

    async def _landed_ids(self, filing: _Read) -> list[str]:
        return [row.event.event_id for row, filed in filing.rows if await self.landed(filed.evidence, told=None if filed.silent else row.event)]

    async def _settled(self, filing: _Read, landed: list[str]) -> list[OwedEvent]:
        """Mark the `landed` events of `filing` owed and delete the rest, in one transaction.

        Returns the events marked owed, which the caller publishes. A silent row is always deleted.

        Raises:
            ServiceUnavailableError: The database did not answer. The filing stays.
        """
        silent = {row.event.event_id for row, filed in filing.rows if filed.silent}
        told = [event_id for event_id in landed if event_id not in silent]
        ended = [row.event.event_id for row, _ in filing.rows if row.event.event_id not in told]
        async with self._database.writing() as session:
            owed = await events_owed.mark_filing_owed(session, filing.filing, told) if told else []
            await events_owed.delete_filing(session, filing.filing, event_ids=ended)
        return owed

    async def filed_on(self, target: str) -> bool:
        """Whether a change of `target` is filed and not yet settled.

        Raises:
            ServiceUnavailableError: The database did not answer.
        """
        async with self._database.reading() as session:
            return bool(await events_owed.filed_on(session, target))

    async def settle_left(self, *, lease_seconds: float, after: FilingCursor | None) -> FilingsSettled:
        """Settle the filings older than `lease_seconds`, oldest first, starting at `after`.

        At most `FILINGS_PER_PASS` are read. One that cannot be judged now stays for a later pass, and one this code cannot
        read is deleted. An outage of the database or OpenFGA ends the pass, and the answer then says `interrupted`. The
        caller publishes the events in `owed`.

        Raises:
            ServiceUnavailableError: The filings could not be read. Nothing was judged.
        """
        async with self._database.reading() as session:
            rows = await events_owed.filings_past_lease(session, lease_seconds=lease_seconds, limit=FILINGS_PER_PASS, after=after)
        following = FilingCursor(owed_at=rows[-1].owed_at, filing=rows[-1].filing) if len({row.filing for row in rows}) >= FILINGS_PER_PASS else None
        filings, unread = _read_filings(rows)
        unreadable = 0
        for unread_filing, age in unread:
            unreadable += await self._delete_unreadable(unread_filing, age)
        judged = unlanded = left = 0
        owed: list[OwedEvent] = []
        for filing in filings:
            try:
                landed = await self._landed_ids(filing)
                settled = await self._settled(filing, landed)
            except DropAtWorkError:
                _left_standing.add(1, {"lance.catalog.reason": "at_work"})
                left += 1
                continue
            except LocationUnreadError as exc:
                left += self._unjudged(filing, exc)
                continue
            except ServiceUnavailableError as exc:
                log.warning("events_relay_judging_stopped", extra={"filing": str(filing.filing), "error": bounded(f"{type(exc).__name__}: {exc}")})
                return FilingsSettled(judged=judged, unlanded=unlanded, left=left, unreadable=unreadable, owed=owed, next=following, interrupted=True)
            except Exception as exc:  # noqa: BLE001 — one bad filing must not stop those after it
                left += self._unjudged(filing, exc)
                continue
            owed.extend(settled)
            judged += 1
            unlanded += len(filing.rows) - len(landed)
        return FilingsSettled(judged=judged, unlanded=unlanded, left=left, unreadable=unreadable, owed=owed, next=following)

    @staticmethod
    def _unjudged(filing: _Read, exc: Exception) -> int:
        """Log and count a filing that could not be judged, and return 1."""
        first = filing.rows[0][1]
        log.error(
            "event_owed_filing_unjudged",
            extra={"filing": str(filing.filing), "door": first.door, "target": first.target, "error": type(exc).__name__},
        )
        _left_standing.add(1, {"lance.catalog.reason": "failed"})
        return 1

    async def _delete_unreadable(self, filing: UUID, age_seconds: float) -> int:
        """Delete a filing this code cannot read, and return how many were deleted (0 or 1).

        It can never be judged, and left in place it would keep the alert on old filings firing.
        """
        # The log line leaves out the body, which can name people.
        async with self._database.writing() as session:
            deleted = await events_owed.delete_filing(session, filing)
        if not deleted:
            return 0
        log.error("event_owed_filing_unreadable", extra={"filing": str(filing), "age_seconds": round(age_seconds, 1)})
        _unreadable.add(1)
        return 1

    async def landed(self, evidence: Evidence, *, told: OwedEvent | None = None) -> bool:
        """Whether the change `evidence` describes landed.

        For a new namespace this also writes its missing `child` edge. `told` is the event filed with the evidence, which
        names the condition of a conditional grant.

        Where the store says that the object's bucket does not exist, no name in it leads anywhere and no dataset is there.
        What ended an object (a drop, a deregister, a deleted tag or branch) is then judged landed, unless a row says that
        the table stands, and what made or changed one (a create, a register, a rename, an undrop, a tag set) not landed,
        although it may have been. Its event would send a reader to an object that nobody can open, and waiting shows no
        more: a filing that cannot be judged would hold the delete that ends the object, for good. An outage or a refusal
        says nothing of the bucket and is raised.

        Raises:
            ServiceUnavailableError: The store, OpenFGA or the database did not answer.
            DropAtWorkError: It cannot be told yet, because a request is still changing the object.
        """
        match evidence:
            case TupleGone() | TupleHeld():
                if self._client is None:  # authorization off: OpenFGA holds no tuple
                    return isinstance(evidence, TupleGone)
                held, _ = await fga_reads.read_tuples(self._client, user=evidence.user, relation=evidence.relation, obj=evidence.object)
                if isinstance(evidence, TupleGone):
                    return not held
                return any(_held_as_told(tup, told) for tup in held)
            case NameResolves():
                return await self._resolves(evidence)
            case Unregistered():
                return await self._unregistered(evidence)
            case NamespaceResolves():
                if evidence.held:
                    return await self._namespace_restored(evidence)
                return await self._namespace_uuid(evidence.segments) != evidence.uuid
            case NamespaceCreated():
                return await self._namespace_created(evidence)
            case RefAt():
                return await run_in_threadpool(self._ref_at, evidence)
            case ProjectStands(project=project) | ProjectGone(project=project):
                async with self._database.reading() as session:
                    stands = await projects.get_project_record(session, project) is not None
                return stands if isinstance(evidence, ProjectStands) else not stands
            case WarehouseEnded(warehouse=warehouse):
                async with self._database.reading() as session:
                    return await warehouse_records.get_warehouse(session, warehouse) is None
            case PrincipalRecorded(principal=principal):
                async with self._database.reading() as session:
                    return await principals.read_record(session, principal) is not None
            case RoleEnded(project=project, role=role):
                async with self._database.reading() as session:
                    return await roles.read_role(session, project, role) is None
            case TrashedUnder(uuid=uuid, attempt=drop):
                return await self._drop_landed(uuid, drop)

    async def _namespace_restored(self, evidence: NamespaceResolves) -> bool:
        """Whether an undrop restored the namespace.

        Raises:
            DropAtWorkError: The undrop is unfinished.
            ServiceUnavailableError: The store or the database did not answer.
        """
        async with self._database.reading() as session:
            record = await trash.get(session, evidence.uuid, kind="namespace")
        if record is not None and record.owed_step in _UNDONE_BY_THE_CATALOG:
            raise DropAtWorkError(f"a door owes the {record.owed_step} of namespace {evidence.uuid}")
        return await self._namespace_uuid(evidence.segments) == evidence.uuid

    async def _namespace_uuid(self, segments: list[str]) -> str | None:
        return await self._resolver.unless_bucket_missing(segments, self._resolver.namespace_uuid(segments), absent=None)

    async def _table(self, segments: list[str], read: Awaitable[ResolvedTable]) -> ResolvedTable:
        return await self._resolver.unless_bucket_missing(segments, read, absent=ResolvedTable(segments=segments))

    async def _resolves(self, evidence: NameResolves) -> bool:
        """Whether the name resolves to the table, and, for a create with rows, whether this create wrote it.

        Raises:
            DropAtWorkError: A change of the table's name is unfinished. The catalog may still undo it, so a name that
                resolves now proves nothing.
            ServiceUnavailableError: The database did not answer.
        """
        row = await self._row(evidence.uuid)
        if row is not None and row.owed_step in _UNDONE_BY_THE_CATALOG:
            raise DropAtWorkError(f"a door owes the {row.owed_step} of table {evidence.uuid}")
        if not evidence.written:
            resolved = await self._table(evidence.segments, self._resolver.table(evidence.segments))
            return resolved.location is not None and resolved.uuid == evidence.uuid
        # Not from the request's cache, which may be older than the write being judged.
        resolved = await self._table(evidence.segments, self._resolver.table_now(evidence.segments))
        if resolved.location is None or resolved.uuid != evidence.uuid:
            return False
        return await run_in_threadpool(self._written_by, resolved.location, evidence.attempt)

    def _written_by(self, location: str, attempt: str | None) -> bool:
        """Whether the table at `location` has a version, and its first was written by the create `attempt` if one is named.

        False when the first version was cleaned up, since its writer can no longer be shown. A create announced twice is
        worse than one never announced, because the table's later commits are announced anyway.

        Raises:
            LocationUnreadError: The store did not answer.
        """
        so = self._settings.storage_options(plane="data")
        if not _read_or_absent(partial(table_objects.holds_a_version, location, so), absent=False, reading=location, so=so):
            return False
        if attempt is None:
            return True
        return _read_or_absent(partial(table_objects.written_by_create, location, so, attempt), absent=None, reading=location, so=so) is not None

    async def _namespace_created(self, evidence: NamespaceCreated) -> bool:
        """Whether the namespace exists under its name and parent. If so, its missing `child` edge is written first.

        Raises:
            ServiceUnavailableError: The store or OpenFGA did not answer.
        """
        now = self._resolver.namespace_uuid_now(evidence.segments)
        if await self._resolver.unless_bucket_missing(evidence.segments, now, absent=None) != evidence.uuid:
            return False
        if await objects.parent_now(self._resolver, self._settings, evidence.segments) != evidence.parent:
            return False
        if self._client is not None:
            await object_grants.complete_namespace_arrival(
                self._client, self._settings, resolver=self._resolver, segments=evidence.segments, uuid=evidence.uuid, actor=evidence.actor
            )
        return True

    async def _drop_landed(self, uuid: str, drop: str) -> bool:
        """Whether the object's row is marked dropped by `drop`. The mark is the drop, so the store is not read."""
        async with self._database.reading() as session:
            record = await trash.get(session, uuid)
        return record is not None and record.drop == drop

    def _ref_at(self, evidence: RefAt) -> bool:
        """Whether the tag or branch is as `evidence` says. A dataset that is gone has neither.

        Raises:
            ServiceUnavailableError: The store did not answer.
        """
        so = self._settings.storage_options(plane="data")

        def refs() -> Mapping[str, Mapping[str, object]] | None:
            dataset = open_dataset(evidence.location, storage_options=so.in_clear(), session=shared_lance_session())
            return dataset.tags.list() if evidence.ref == "tag" else dataset.branches.list()

        listed = _read_or_absent(refs, absent=None, reading=evidence.location, so=so)
        if listed is None:
            return evidence.gone
        entry = listed.get(evidence.name)
        if evidence.gone:
            incarnation = versions.tag_incarnation if evidence.ref == "tag" else versions.identifier_of
            return entry is None or (evidence.identifier is not None and incarnation(entry) != evidence.identifier)
        if entry is None:
            return False
        if evidence.version is None:
            return evidence.since is None or _created_since(entry, evidence.since)
        if entry.get("version") != evidence.version or recorded_branch(entry.get("branch")) != evidence.branch:
            return False
        return evidence.since is None or _updated_since(entry, evidence.since)

    async def _unregistered(self, evidence: Unregistered) -> bool:
        """Whether the table was destroyed or deregistered: it has no row, or only one that waits for its bytes to be deleted.

        The row alone says so. A name leads to a uuid only through that uuid's row, and a table whose name went while its
        row stands was lost by its bucket, not deregistered.

        Raises:
            DropAtWorkError: A request is changing the table, or its drop is unfinished.
            ServiceUnavailableError: The database did not answer.
        """
        if evidence.uuid is None:
            return await self._unidentified_gone(evidence)
        row = await self._row(evidence.uuid)
        if row is not None and row.owed_step is not None:
            raise DropAtWorkError(f"the {row.owed_step} of table {evidence.uuid} is still to be completed")
        return row is None or row.residue

    async def _unidentified_gone(self, evidence: Unregistered) -> bool:
        """Whether a table that had no row was deregistered: no row holds its location and its name does not lead there.

        Raises:
            DropAtWorkError: Its deregister is unfinished.
        """
        async with self._database.reading() as session:
            held = await table_rows.at_path(session, evidence.location)
        if held is not None and held.owed_step == "deregister":
            raise DropAtWorkError(f"a deregister of the table at {evidence.location} is still to be completed")
        if held is not None:
            return False
        return (await self._table(evidence.segments, self._resolver.table_now(evidence.segments))).location != evidence.location

    async def _row(self, uuid: str) -> table_rows.TableRow | None:
        async with self._database.reading() as session:
            return (await table_rows.of_uuids(session, [uuid])).get(uuid)

    async def publish(self, *owed: OwedEvent | None) -> None:
        """Publish the events `owed`. Never raises: what is not published stays owed for the relay."""
        await self._control.send(*(event for event in owed if event is not None and event.topic == "control"))
        markers = [event for event in owed if event is not None and event.topic == "lineage"]
        if markers and self._publisher is not None:
            await self._publisher.send(*markers)

    async def mark_sent(self, filed: OwedEvent | None, announcement: Announcement) -> OwedEvent | None:
        """Mark the announcement's row owed after its change, in a transaction of its own.

        `filed` is the event as filed, or `None` when it is sent with other content or was never filed. It is then signed
        again and its row is written.

        Raises:
            Exception: Whatever stopped the row from being marked. It stays for the relay.
        """
        if filed is not None:
            async with self._database.writing() as session:
                if (owed := await events_owed.mark_owed(session, filed.event_id, body=filed.body)) is not None:
                    return owed
        # Also reached when the relay deleted the row because it judged the change before it landed.
        sealed = await self._seal(announcement, naming=True)
        async with self._database.writing() as session:
            return await _owed(session, sealed if isinstance(sealed, OwedEvent) else None)

    async def mark_in(self, session: AsyncSession, filed: OwedEvent | None, announcement: Announcement) -> OwedEvent | None:
        """Mark the announcement's row owed in `session`, the transaction that makes its change.

        Raises:
            ControlEventUnsignedError: The event cannot be signed.
        """
        if filed is not None and (owed := await events_owed.mark_owed(session, filed.event_id, body=filed.body)) is not None:
            return owed
        sealed = await self._seal(announcement, naming=False)
        return await _owed(session, sealed if isinstance(sealed, OwedEvent) else None)

    async def send_direct(self, marker: LineageMarker) -> None:
        """Send a marker that was not filed. Never raises."""
        await self._lineage.emit_write(
            table_id=fga_ids.canonical_object_id(marker.segments),
            namespace=fga_ids.parent_namespace_id(marker.segments) or "",
            author=marker.author,
            version=None,
            operation=marker.operation,
            fields=_marker_fields(marker),
        )


class _FiledAs(BaseModel):
    """How one announcement was filed. `event` is `None` when events of its kind are off or it is sent directly."""

    model_config = ConfigDict(frozen=True)

    announcement: Announcement
    event: OwedEvent | None
    direct: bool = False
    #: The id of a row filed while control events are off, deleted after the change.
    silent: str | None = None


class Filing:
    """The events one request filed, and how it sends them.

    When the change is a row of the catalog's database, call `owe` in its transaction and `sent` after the commit, so the
    change and its event commit together. For any other change, call `send` once it is made.
    """

    def __init__(self, announcer: Announcer, filing: UUID, *, reused: Mapping[str, FiledEvent], filed: Mapping[str, _FiledAs], ended: frozenset[str]) -> None:
        self._announcer = announcer
        self._filing = filing
        self._reused = reused
        self._ended = ended
        self._filed = filed
        self._tried: set[str] = set()

    def untried(self) -> list[str]:
        """The ids of the rows neither sent nor left to the relay, so whose change did not happen.

        Leaves out a row that shares its id with an earlier request's, unless that one was judged not to have landed: the
        earlier request may have made the change.
        """
        reused = {earlier.event.event_id for earlier in self._reused.values()} - self._ended
        filed_ids = [filed.event.event_id if filed.event is not None else filed.silent for filed in self._filed.values()]
        return [event_id for event_id in filed_ids if event_id is not None and event_id not in self._tried and event_id not in reused]

    @asynccontextmanager
    async def changing(self) -> AsyncGenerator[None]:
        """Wrap the change, and withdraw the untried events when it is refused.

        Without this the relay would judge a refused change by evidence that someone else's earlier change may satisfy. A
        failure that may have changed something leaves the events to the relay.
        """
        try:
            yield
        except LanceNamespaceError as exc:
            if not isinstance(exc, ServiceUnavailableError | InternalError | request_lease.ChangeLanded):
                await self._withdraw()
            raise

    async def _withdraw(self) -> None:
        untried = self.untried()
        self._tried.update(untried)
        if not untried:
            return
        try:
            async with self._announcer.database.writing() as session:
                await events_owed.delete_filing(session, self._filing, event_ids=untried)
        except Exception as exc:  # noqa: BLE001 — the caller is told the refusal, and the relay settles what is left
            log.warning("event_owed_filing_unsettled", extra={"filing": str(self._filing), "error": bounded(f"{type(exc).__name__}: {exc}")})

    def of(self, announcement: Announcement) -> Announcement:
        """`announcement` under the id it is sent with, an earlier request's if that one filed the same change."""
        return _as_filed(announcement, self._reused)

    def _filed_as(self, announcement: Announcement) -> tuple[Announcement, _FiledAs | None]:
        """`announcement` as sent, and how it was filed, or `None` when its content differs from what was filed."""
        sent = self.of(announcement)
        filed = self._filed.get(announcement_intents.identity(sent))
        return sent, filed if filed is not None and filed.announcement == sent else None

    async def send(self, announcement: Announcement) -> None:
        """Mark the event owed and publish it, after its change is made. It need not have been filed.

        Never raises. A row that could not be marked stays for the relay.
        """
        sent, filed = self._filed_as(announcement)
        if filed is not None and filed.direct and isinstance(sent.message, LineageMarker):
            await self._announcer.send_direct(sent.message)
            return
        if filed is not None and filed.silent is not None:
            self._tried.add(filed.silent)
            try:
                async with self._announcer.database.writing() as session:
                    await events_owed.delete_filing(session, self._filing, event_ids=[filed.silent])
            except Exception as exc:  # noqa: BLE001 — the change is made, and the relay deletes the row
                log.warning("event_owed_filing_unsettled", extra={"filing": str(self._filing), "error": bounded(f"{type(exc).__name__}: {exc}")})
            return
        if filed is not None and filed.event is None:
            return
        if filed is not None and filed.event is not None:
            self._tried.add(filed.event.event_id)
        try:
            owed = await self._announcer.mark_sent(filed.event if filed is not None else None, sent)
        except Exception as exc:  # the change is made, so the request does not fail
            log.warning("event_owed_not_marked", extra={"filing": str(self._filing), "error": bounded(f"{type(exc).__name__}: {exc}")}, exc_info=exc)
            return
        await self._announcer.publish(owed)

    def leave_to_the_relay(self, announcement: Announcement) -> None:
        """Keep the announcement's row filed, for a change that is made but has a step left that the relay finishes.

        Once the door's lease has passed, the relay finishes the step and then sends the event.
        """
        _, filed = self._filed_as(announcement)
        if filed is not None and (event_id := filed.event.event_id if filed.event is not None else filed.silent) is not None:
            self._tried.add(event_id)

    async def owe(self, session: AsyncSession, announcement: Announcement) -> OwedEvent | None:
        """Mark a control event owed in `session`, the transaction that makes its change.

        Returns what to pass to `sent` after the commit, `None` when control events are off.

        Raises:
            TypeError: `announcement` holds a lineage marker.
            ControlEventUnsignedError: The event cannot be signed.
        """
        sent, filed = self._filed_as(announcement)
        if not isinstance(sent.message, ControlMessage):
            raise TypeError(f"only a control announcement is owed in its change's transaction, not a {type(sent.message).__name__}")
        if filed is not None and filed.silent is not None:
            self._tried.add(filed.silent)
            await events_owed.delete_filing(session, self._filing, event_ids=[filed.silent])
            return None
        if filed is not None and filed.event is None:
            return None
        if filed is not None and filed.event is not None:
            self._tried.add(filed.event.event_id)
        return await self._announcer.mark_in(session, filed.event if filed is not None else None, sent)

    async def sent(self, *owed: OwedEvent | None) -> None:
        """Publish what `owe` returned. Call it after the transaction committed."""
        await self._announcer.publish(*owed)

    async def send_grant_changes(
        self, filed: Mapping[TupleKey, Announcement], changed: Iterable[fga_writes.ClientTuple], *, action: GrantAction, actor: str | None, reason: str
    ) -> None:
        """Announce each tuple of `changed` that names someone, also one written after the filing was made."""
        for t in changed:
            if fga_ids.names_someone(t.user):
                await self.send(filed.get((t.object, t.relation, t.user)) or _grant_change(t, action=action, actor=actor, reason=reason))


def _marker_fields(marker: LineageMarker) -> EmitFields:
    return EmitFields(
        source_uri=marker.source_uri,
        uuids=marker.uuids,
        event_time=marker.event_time,
        renamed_from=fga_ids.canonical_object_id(marker.renamed_from) if marker.renamed_from is not None else None,
        originator=marker.originator,
    )


async def seal_marker(emitter: LineageEmitter, marker: LineageMarker) -> CloudEvent | None:
    """Sign and envelope a marker without publishing it. `None` when it is not to be announced.

    Raises:
        UnsignedMarkerError: The catalog signs, but not a marker that names no author.
        SigningKeyUnavailableError: The catalog's signing key could not be read.
        CanonError: The event has no canonical form.
    """
    return await emitter.seal_write(
        table_id=fga_ids.canonical_object_id(marker.segments),
        namespace=fga_ids.parent_namespace_id(marker.segments) or "",
        author=marker.author,
        version=None,
        operation=marker.operation,
        fields=_marker_fields(marker),
    )


async def _owed(session: AsyncSession, sealed: OwedEvent | None) -> OwedEvent | None:
    """Mark the intended row with this event's id owed, or write one. `None` when the row was already sent or refused."""
    if sealed is None:
        return None
    if (owed := await events_owed.mark_owed(session, sealed.event_id, body=sealed.body)) is not None:
        return owed
    return next(iter(await events_owed.owe(session, [sealed])), None)


def _as_filed(announcement: Announcement, reused: Mapping[str, FiledEvent]) -> Announcement:
    earlier = reused.get(announcement_intents.identity(announcement))
    if earlier is None:
        return announcement
    return announcement_intents.reusing(announcement, event_id=earlier.event.event_id, event_time=_event_time_of(earlier))


def grant_changes(tuples: Iterable[fga_writes.ClientTuple], *, action: GrantAction, actor: str | None, reason: str) -> dict[TupleKey, Announcement]:
    """One announcement for each of `tuples` that names someone who can be notified, keyed by the tuple."""
    return {(t.object, t.relation, t.user): _grant_change(t, action=action, actor=actor, reason=reason) for t in tuples if fga_ids.names_someone(t.user)}


class RoleEnding(BaseModel):
    """The announcements of a role's deletion and of each grant it takes away."""

    model_config = ConfigDict(frozen=True)

    ended: Announcement
    grants: dict[TupleKey, Announcement]

    def announcements(self) -> list[Announcement]:
        return [self.ended, *self.grants.values()]

    def owing(self, filing: Filing) -> Callable[[AsyncSession], Awaitable[OwedEvent | None]]:
        """The callback that marks the deletion owed in the transaction that deletes the role's row."""
        return partial(filing.owe, announcement=self.ended)

    async def send(self, filing: Filing, removed: Iterable[fga_writes.ClientTuple], *, owed: OwedEvent | None, actor: str | None, reason: str) -> None:
        """Publish the deletion marked `owed`, then announce each grant in `removed`."""
        await filing.sent(owed)
        await filing.send_grant_changes(self.grants, removed, action="grant_revoked", actor=actor, reason=reason)


async def role_ending(client: OpenFgaClient | None, role: RoleRecord, *, actor: str | None, reason: str) -> RoleEnding:
    """What deleting `role` will announce: the deletion, and every tuple that names the role or is on it.

    Raises:
        ServiceUnavailableError: OpenFGA did not answer a read.
    """
    held: list[fga_writes.ClientTuple] = []
    if client is not None:
        role_obj = roles.role_object(role.id)
        held = [
            *await subject_tuples.tuples_naming(client, roles.assignees_of(role.id)),
            *(t for t in await fga_reads.read_object_tuples(client, role_obj) if t.object == role_obj),
        ]
    ended = CatalogControlEvent(
        action="role_deleted",
        object_type="role",
        object_id=roles.role_object(role.id),
        actor=actor,
        extra={"project": role.project, "name": role.name, "deleted": len(held)},
    )
    return RoleEnding(
        ended=Announcement(evidence=RoleEnded(project=role.project, role=str(role.id)), message=ControlMessage(event=ended)),
        grants=grant_changes(held, action="grant_revoked", actor=actor, reason=reason),
    )


def _held_as_told(held: fga_writes.ClientTuple, told: OwedEvent | None) -> bool:
    """Whether `held` has the condition and parameters that the filed event `told` names, or none if it names none."""
    extra = {} if told is None else CatalogControlEvent.model_validate(CloudEvent.model_validate_json(told.body).data).extra
    if held.condition is None:
        return "condition" not in extra
    if held.condition.name != extra.get("condition"):
        return False
    context = held.condition.context or {}
    return all(context.get(name) == value for name, value in extra.get("condition_context", {}).items())


def grant_announcement(
    t: fga_writes.ClientTuple,
    *,
    action: GrantAction,
    actor: str | None,
    object_name: str | None = None,
    object_uuid: str | None = None,
    namespace_uuid: str | None = None,
    extra: Mapping[str, object] | None = None,
) -> Announcement:
    """The announcement of adding or revoking the tuple `t`. `extra` is added to its relation and subject."""
    event = CatalogControlEvent(
        action=action,
        object_type="grant",
        object_id=t.object,
        object_name=object_name,
        object_uuid=object_uuid,
        namespace_uuid=namespace_uuid,
        actor=actor,
        extra={"relation": t.relation, "subject": t.user, **(extra or {})},
    )
    evidence: Evidence = (
        TupleHeld(user=t.user, relation=t.relation, object=t.object)
        if action == "grant_added"
        else TupleGone(user=t.user, relation=t.relation, object=t.object)
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))


def _grant_change(t: fga_writes.ClientTuple, *, action: GrantAction, actor: str | None, reason: str) -> Announcement:
    return grant_announcement(t, action=action, actor=actor, extra={"reason": reason})


async def get_announcer(
    request: Request,
    *,
    settings: SettingsDep,
    client: FgaClientDep,
    database: DatabaseDep,
    resolver: ResolverDep,
    control: ControlEmitterDep,
) -> Announcer:
    """This request's `Announcer`.

    The originator header is read off the request, so that it does not become a documented parameter of every endpoint. The
    lineage emitter is the app's, because a marker carries the originator of the request that filed it.
    """
    return Announcer(
        settings,
        client=decisions.wired(settings, client),
        database=database,
        resolver=resolver,
        control=control,
        lineage=app_wire(request, "lineage_emitter", LineageEmitter),
        originator=originator_hint(request.headers.get("x-lance-originator")),
        publisher=app_wire(request, "owed_publisher", OwedPublisher, none_is_off=True),
    )


AnnouncerDep = Annotated[Announcer, Depends(get_announcer)]


def _read_or_absent[T](read: Callable[[], T], *, absent: T, reading: str, so: StorageOptions) -> T:
    """The answer of `read`, or `absent` when the store says that nothing is at `reading`, or that its bucket does not exist.

    Raises:
        LocationUnreadError: The store did not answer.
    """
    try:
        return read()
    except (OSError, ValueError) as exc:
        if reads_as_absent(exc) or warehouses.is_in_a_missing_bucket(reading, so):
            return absent
        raise LocationUnreadError(f"the store did not answer reading {reading}; it is judged again") from exc


def _created_since(entry: Mapping[str, object], since: datetime) -> bool:
    """Whether a tag (`created_at`, a datetime) or a branch (`create_at`, whole seconds) was created at or after `since`."""
    match entry.get("created_at"), entry.get("create_at"):
        case datetime() as created, _:
            return created >= since
        case _, int() as created:
            return created >= int(since.timestamp())
        case _:
            return False


def _updated_since(entry: Mapping[str, object], since: datetime) -> bool:
    """Whether a tag was last moved at or after `since`."""
    updated = entry.get("updated_at")
    return isinstance(updated, datetime) and updated >= since
