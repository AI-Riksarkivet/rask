"""A door's announcements, filed before its change as rows of the events the catalog owes, and sent from those rows
([[LH-576]], ADR 0205, ADR 0230 §7).

A door builds what it will announce before it changes anything and wraps its change and its sends in
:meth:`Announcer.announcing`, which writes each announcement ``intended`` (`catalog.services.events_owed`), signed as it
will be published, with the evidence a judge reads, in one committed transaction before the change. The door sends each
through the :class:`Filing` that yields, which marks its row owed and publishes it; a door whose change is itself a row
of the catalog's database marks it owed in that change's own transaction (:meth:`Filing.owe`), so the row and its event
commit together. What a door that stopped left ``intended`` is judged by the relay of events owed
(:meth:`Announcer.settle_left`): each event is marked owed where the store shows its change landed and deleted where it
did not (:mod:`catalog.services.announcement_intents` says why).
"""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid7

from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ConcurrentModificationError, ServiceUnavailableError
from openfga_sdk import OpenFgaClient
from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlmodel.ext.asyncio.session import AsyncSession

from catalog.api.authz import decisions
from catalog.api.dependencies import ControlEmitterDep, DatabaseDep, FgaClientDep, Resolver, ResolverDep, SettingsDep, app_wire, originator_hint
from catalog.core.config import Settings
from catalog.core.lineage_emit import EmitFields, LineageEmitter, UnsignedMarkerError
from catalog.schemas import RoleRecord
from catalog.services import announcement_intents, events_owed, principals, projects, roles, subject_tuples, table_claims
from catalog.services.announcement_intents import (
    Announcement,
    ControlMessage,
    Evidence,
    Filed,
    LineageMarker,
    NameResolves,
    NamespaceResolves,
    PrincipalRecorded,
    ProjectGone,
    ProjectStands,
    RoleEnded,
    TrashedUnder,
    TupleGone,
    TupleHeld,
    Unregistered,
    WarehouseEnded,
)
from catalog.services.events_owed import FiledEvent, FilingCursor, OwedEvent
from catalog.services.owed_control import CatalogControl, ControlEventUnsignedError
from catalog.services.owed_publisher import OwedPublisher, bounded, owed_body
from lakehouse.database import Database
from lakehouse.events.cloud_events import CloudEvent
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.events.lineage_events import DatasetUuids
from lakehouse.events.signing import CanonError
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.signing_key import SigningKeyUnavailableError
from lakehouse.problems.outage import store_refusal
from lakehouse.records import location_claims, trash, warehouse_records
from lakehouse.storage import conditional_records


log = logging.getLogger(__name__)

_meter = metrics.get_meter("lance.catalog")
_left_standing = _meter.create_counter(
    "catalog.events_owed.filings_left",
    unit="{filing}",
    description="Filings past their lease the relay left intended, by why: `at_work` (a door is acting on the table a "
    "drop, a deregister or a cascade filed for) or `failed` (judging it raised, logged as `event_owed_filing_unjudged` "
    "with its filing).",
)
_unreadable = _meter.create_counter(
    "catalog.events_owed.filings_unreadable",
    unit="{filing}",
    description="Filings past their lease the relay deleted unread: no filing with evidence this catalog reads exactly, so "
    "never judgeable and nothing of them sent; each is logged as `event_owed_filing_unreadable` with its filing.",
)

#: What :meth:`Announcer._seal` answers for a marker the catalog sends directly and files nowhere.
DIRECT = sentinel("DIRECT")
type Direct = DIRECT

#: How many filings one pass of the relay judges, so a pass stays bounded however long the relay was away.
FILINGS_PER_PASS = 200


def create_series() -> None:
    """Create every reason's series at 0, so the first filing left for one is an increase."""
    for reason in ("at_work", "failed"):
        _left_standing.add(0, {"lance.catalog.reason": reason})
    _unreadable.add(0)


def _second(at: datetime) -> datetime:
    return at.replace(microsecond=0)


type GrantAction = Literal["grant_added", "grant_revoked"]
#: A tuple's place in what a door filed: its object, relation and user.
type TupleKey = tuple[str, str, str]


class FilingsSettled(BaseModel):
    """What one pass over the filings doors left did: filings judged, their events marked owed (``owed``) and deleted
    (``unlanded``), filings left intended, and filings deleted unread."""

    model_config = ConfigDict(frozen=True)

    judged: int = 0
    unlanded: int = 0
    left: int = 0
    unreadable: int = 0
    owed: list[OwedEvent] = []
    #: Where the next pass resumes, past the last filing this one read where it read a whole batch; ``None`` once it read
    #: the last, so the next starts again from the oldest.
    next: FilingCursor | None = None
    #: The pass stopped at an outage: the store, OpenFGA or the database did not answer a judgement.
    interrupted: bool = False


class DropAtWorkError(Exception):
    """A door is acting on the table a drop, a deregister or a cascade filed for, or a recoverable drop's own fence still
    stands, so whether that door retired it is not yet the store's to tell: its filing stands for a later judgement."""


class WithdrawalLeftError(DropAtWorkError):
    """A recoverable drop did not detach its table, and its trash record is left for the relay to withdraw: the door
    judging it may not fence the claim it has read."""


class _Read(BaseModel):
    """One filing's rows, each with what it filed, and the age of its oldest, as read."""

    model_config = ConfigDict(frozen=True)

    filing: UUID
    rows: list[tuple[FiledEvent, Filed]]
    age_seconds: float


def _read_filings(rows: Iterable[FiledEvent]) -> tuple[list[_Read], list[tuple[UUID, float]]]:
    """``rows`` grouped by filing, in the order read, and each filing holding a row this code cannot read exactly, with
    its age."""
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
    """The ``eventTime`` of the lineage marker ``row`` holds, which its run id derives from; ``None`` for a control row."""
    if row.event.topic != "lineage":
        return None
    try:
        time = CloudEvent.model_validate_json(row.event.body).data.get("eventTime")
    except ValidationError:
        return None
    return time if isinstance(time, str) else None


class Announcer:
    """Where one request's announcements are filed, judged and sent: the catalog's database the filings are rows of, the
    store, OpenFGA and the request's resolver to judge a change by, and the two lanes (:func:`get_announcer`)."""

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
        """A table's lifecycle marker as this request announces it, its time fixed now."""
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
        """File ``announcements`` ``intended`` before the change ``door`` makes on ``target``, in one committed transaction,
        and delete what of them the door never tried to send once the block returns; a block that raises leaves them, and
        so does a send that failed, which the relay judges once the store shows whether each change landed.

        What an earlier request filed on ``target`` is read first. Each filing there past :data:`announcement_intents.LEASE`,
        its door gone, is judged and settled (its landed events marked owed and sent, the rest deleted) before this door
        files, so a row this door files never meets one a dead door left. Each announcement of the same change for the same
        caller (:func:`announcement_intents.identity`) is filed under the earlier one's id: a row still ``intended`` (its
        door inside its lease) becomes this filing's on its write, with a lease of this door's, and one owed already is
        left as it is, so this door, that request and the relay send one event, whichever landed the change. A list with
        nothing in it files nothing.

        Raises:
            ServiceUnavailableError: The store, OpenFGA or the catalog's database did not answer a read, a settlement or
                the filing; nothing was changed.
            ControlEventUnsignedError: An announcement cannot be signed; nothing was changed.
            ConcurrentModificationError: A recoverable drop filed on ``target`` is not settled yet; nothing was changed.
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
        filed_at = await self._store_clock(filed_now)
        rows: list[tuple[OwedEvent, dict[str, object]]] = []
        filed: dict[str, _FiledAs] = {}
        for announcement in filed_now:
            sealed = await self._seal(announcement, naming=True)
            key = announcement_intents.identity(announcement)
            filed[key] = _FiledAs(announcement=announcement, event=sealed if isinstance(sealed, OwedEvent) else None, direct=sealed is DIRECT)
            if isinstance(sealed, OwedEvent):
                stamp = filed_at if isinstance(announcement.evidence, Unregistered) else None
                rows.append((sealed, Filed(door=door, target=target, identity=key, evidence=announcement.evidence, filed_at=stamp).model_dump(mode="json")))
        async with self._database.filing() as session:
            await events_owed.intend(session, filing_id, rows)
        sending = Filing(self, filing_id, reused=reused, filed=filed, ended=frozenset(ended))
        yield sending
        if not (untried := sending.untried()):
            return
        # What the door never tried to send, of a change only it filed, did not happen. A row whose send it tried and
        # failed stays for the relay to judge by its evidence, and so does one filed under an earlier request's id (that
        # request may have made the change) and one another filing took over since (it carries that filing's id).
        try:
            async with self._database.writing() as session:
                await events_owed.delete_filing(session, filing_id, event_ids=untried)
        except Exception as exc:  # noqa: BLE001 — after the change: an unsettled filing is the relay's to judge, never the request's failure
            log.warning("event_owed_filing_unsettled", extra={"filing": str(filing_id), "error": bounded(f"{type(exc).__name__}: {exc}")})

    async def _store_clock(self, announcements: Sequence[Announcement]) -> datetime | None:
        """The store's clock now, read off the claim of the first table an ``Unregistered`` evidence names, which a trash
        record the store stamps since is ordered against; ``None`` where no evidence reads one.

        Raises:
            ServiceUnavailableError: The store did not answer.
        """
        located = next((a.evidence.location for a in announcements if isinstance(a.evidence, Unregistered)), None)
        if located is None:
            return None
        return await self._read(partial(location_claims.store_now, table_claims.claim_store(self._settings), located))

    async def _seal(self, announcement: Announcement, *, naming: bool) -> OwedEvent | Direct | None:
        """``announcement``'s message signed and enveloped as its row keeps it; ``None`` where its lane is off, and
        :data:`DIRECT` for a marker the catalog leaves unsigned while it signs, which no row could prove the catalog's, so
        it is sent once its change is made and filed nowhere. A control event is first named by its uuids where ``naming``
        (a read of the store, so never inside a transaction).

        Raises:
            ControlEventUnsignedError: It cannot be signed: the catalog's key is unresolved.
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
        """The oldest earlier row of each identity in ``wanted``, which this door's announcement of that identity is one
        event with, and each filing its door left past its lease, with the ids of its events that landed. A filing whose
        door may still be at work is not judged: that door sends what it filed."""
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
                # Judged without withdrawing a drop's trash record: that fences the claim this door has read.
                left.append((filing, await self._landed_ids(filing, withdrawing=False)))
            except WithdrawalLeftError:
                continue
            except DropAtWorkError as at_work:
                # A drop on this door's own object whose fence may lapse at any moment: acting now, an undrop could
                # restore the table its drop detached before that drop is told, and the drop would never be.
                raise ConcurrentModificationError(f"{at_work}; retry once it has settled") from at_work
        return reused, left

    async def _landed_ids(self, filing: _Read, *, withdrawing: bool = True) -> list[str]:
        return [row.event.event_id for row, filed in filing.rows if await self.landed(filed.evidence, withdrawing=withdrawing, filed_at=filed.filed_at)]

    async def _settled(self, filing: _Read, landed: list[str]) -> list[OwedEvent]:
        """Mark the events ``landed`` of ``filing`` owed and delete the rest it still holds intended, in one transaction;
        the events marked owed, which the caller publishes (a door at once, the relay through its own checks).

        Raises:
            ServiceUnavailableError: The catalog's database did not answer; the filing stands for the next judgement.
        """
        unlanded = [row.event.event_id for row, _ in filing.rows if row.event.event_id not in landed]
        async with self._database.writing() as session:
            owed = await events_owed.mark_filing_owed(session, filing.filing, landed)
            await events_owed.delete_filing(session, filing.filing, event_ids=unlanded)
        return owed

    async def filed_on(self, target: str) -> bool:
        """Whether a door's announcements on the object ``target`` stand intended, its change not yet told.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer.
        """
        async with self._database.reading() as session:
            return bool(await events_owed.filed_on(session, target))

    async def settle_left(self, *, lease_seconds: float, after: FilingCursor | None) -> FilingsSettled:
        """Judge each filing whose events have stood intended past ``lease_seconds``, at most :data:`FILINGS_PER_PASS` filings, oldest
        first: its events whose change the store shows landed are marked owed, as the door built them, and the rest are
        deleted. The relay publishes what this marks owed.

        A filing a drop at work is still deciding, and one whose judgement raises anything but an outage, stand for the
        next pass, which resumes past the last filing this one read (``after`` is where the pass before stopped); one whose
        evidence this code cannot read exactly is deleted unread. An outage stops the pass: what it judged before is in the
        answer, which says it was interrupted, and the filing being judged stands for the next pass.

        Raises:
            ServiceUnavailableError: The catalog's database did not answer the read of the filings; nothing was judged.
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
            except ServiceUnavailableError as exc:
                log.warning("events_relay_judging_stopped", extra={"filing": str(filing.filing), "error": bounded(f"{type(exc).__name__}: {exc}")})
                return FilingsSettled(judged=judged, unlanded=unlanded, left=left, unreadable=unreadable, owed=owed, next=following, interrupted=True)
            except Exception as exc:  # noqa: BLE001 — one filing that cannot be judged must not stop every filing after it
                # Judged alone: a record or a claim that cannot be read leaves this filing standing, said once a pass by
                # its filing, and the rest of the batch is judged.
                first = filing.rows[0][1]
                log.error(
                    "event_owed_filing_unjudged",
                    extra={"filing": str(filing.filing), "door": first.door, "target": first.target, "error": type(exc).__name__},
                )
                _left_standing.add(1, {"lance.catalog.reason": "failed"})
                left += 1
                continue
            owed.extend(settled)
            judged += 1
            unlanded += len(filing.rows) - len(landed)
        return FilingsSettled(judged=judged, unlanded=unlanded, left=left, unreadable=unreadable, owed=owed, next=following)

    async def _delete_unreadable(self, filing: UUID, age_seconds: float) -> int:
        """Delete the filing ``filing``, which holds a row this code cannot read exactly; 1 where it held one still."""
        # DELETED UNREAD. A filing this code cannot read exactly (`announcement_intents._Evidence`) can never be judged by
        # it, so it announces nothing; left, it would stand for good and keep the intended-row alert firing. The ERROR
        # line and the counter are its trace, without its body, which can name principals. It is past its lease, so a
        # door running another version of the code (a rolling upgrade) has stopped.
        async with self._database.writing() as session:
            deleted = await events_owed.delete_filing(session, filing)
        if not deleted:
            return 0
        log.error("event_owed_filing_unreadable", extra={"filing": str(filing), "age_seconds": round(age_seconds, 1)})
        _unreadable.add(1)
        return 1

    async def landed(self, evidence: Evidence, *, withdrawing: bool = True, filed_at: datetime | None = None) -> bool:
        """Whether the change ``evidence`` names landed, as the store, OpenFGA or the catalog's database shows it. A
        recoverable drop judged not to have detached its table has its trash record withdrawn (:meth:`_drop_landed`),
        unless ``withdrawing`` is off. ``filed_at`` is the store's clock when the evidence was filed, which a trash
        record written since is told by.

        Raises:
            ServiceUnavailableError: The store, OpenFGA or the catalog's database did not answer.
            trash.UnreadableTrashRecordError: A trash record is filed and is none, so it shows neither outcome.
            DropAtWorkError: A drop's, a deregister's or a cascade's outcome cannot be told yet.
        """
        match evidence:
            case TupleGone() | TupleHeld():
                if self._client is None:  # authorization off: OpenFGA holds no tuple
                    return isinstance(evidence, TupleGone)
                held, _ = await fga_reads.read_tuples(self._client, user=evidence.user, relation=evidence.relation, obj=evidence.object)
                return bool(held) if isinstance(evidence, TupleHeld) else not held
            case NameResolves():
                resolved = await self._resolver.table(evidence.segments)
                return resolved.location is not None and resolved.uuid == evidence.uuid
            case Unregistered():
                return await self._unregistered(evidence, filed_at=filed_at)
            case NamespaceResolves():
                names_it = await self._resolver.namespace_uuid(evidence.segments) == evidence.uuid
                return names_it if evidence.held else not names_it
            case ProjectStands(project=project) | ProjectGone(project=project):
                async with self._database.reading() as session:
                    stands = await projects.get_project_record(session, project) is not None
                return stands if isinstance(evidence, ProjectStands) else not stands
            case WarehouseEnded(warehouse=warehouse):
                async with self._database.reading() as session:
                    return await warehouse_records.get_warehouse(session, warehouse) is None
            case PrincipalRecorded(principal=principal):
                # Judged in a transaction of its own: no door calls this while its own is open.
                async with self._database.reading() as session:
                    return await principals.read_record(session, principal) is not None
            case RoleEnded(project=project, role=role):
                async with self._database.reading() as session:
                    return await roles.read_role(session, project, role) is None
            case TrashedUnder(uuid=uuid, attempt=drop):
                return await self._drop_landed(uuid, drop, withdrawing=withdrawing)

    async def _drop_landed(self, uuid: str, drop: str, *, withdrawing: bool) -> bool:
        """Whether the recoverable drop ``drop`` detached the table ``uuid`` names.

        Its trash record proves it once stamped (``trash.stamp_detached``), and no record of this drop's own disproves it.
        A record of its own left unstamped (the drop ended between its record and its stamp) is judged from the claim on
        the table's location: read, the holder it names resolved, read again unchanged. While a fence on it stands, a door
        is at work and nothing is told. Every door that unregisters the table or moves it to another name (a rename, a
        drop, a deregister, a cascade) writes the claim first, fencing it, and can only fence a table still registered.
        An undrop may take the claim without writing it, since the claim already names the table, but an undrop only
        makes the table resolve, which this judgement reads as not landed. So a claim still fenced by this drop, whose
        holder names no such table, shows that nothing but this drop's detach unregistered the table: it is stamped, and
        landed. Any other claim shows the table registered, or moved by a door that found it registered, after this drop
        fenced it: the drop did not detach it, and its record, which would keep a live table out of maintenance and
        answer for a drop that never happened, is withdrawn under a fence of the judge's own.
        """
        store = table_claims.claim_store(self._settings)
        root, so = store.control_root, store.storage_options
        record = await self._read(partial(trash.get, root, so, uuid))
        if record is None or record.drop != drop:
            return False
        if record.detached:
            return True
        first = await self._read(partial(location_claims.read, store, record.location))
        if first is None or first.claim.uuid != uuid or first.claim.released_at is not None:
            return await self._withdrawn(record, None, withdrawing=withdrawing)
        holder = await self._resolver.table_now(first.claim.segments)
        second = await self._read(partial(location_claims.read, store, record.location))
        now = await self._read(partial(location_claims.store_now, store, record.location))
        fence = second.claim.fence if second is not None else None
        if second is None or second.etag != first.etag or (fence is not None and now - fence.at < location_claims.LEASE):
            raise DropAtWorkError(f"a door is at work on table {uuid}")
        if (holder.location is None or holder.uuid != uuid) and fence is not None and fence.token == drop:
            if not await self._read(partial(trash.stamp_detached, root, so, record)):
                raise DropAtWorkError(f"the trash record of table {uuid} changed while it was judged")
            return True
        return await self._withdrawn(record, second, withdrawing=withdrawing)

    async def _unregistered(self, evidence: Unregistered, *, filed_at: datetime | None) -> bool:
        """Whether the table ``evidence`` names is registered under no name, and kept by the trash, by a record written no
        earlier than ``filed_at``, only where its door retires a table into it.

        The record is ordered against the filing by the store's own clock on both (the record's stamp, and the store's
        clock the door read as it filed), never by a pod's clock or the database's (``dropped_at``
        is the dropping pod's): a record written before the filing is a stale one a live table carried, which neither
        shows nor refutes this door's retire. The stamp is the record's last write, so a stale record rewritten since
        the filing reads as written since; the trash release's wait for the relay notes nothing on it for that reason.
        With no ``filed_at`` every record counts.

        The claim on its location is read, the door's name and the name the claim holds the table under resolved, and
        the claim read again unchanged: a rename hands the claim over, fenced, before its destination is registered, so
        a claim that changed or carries a fence within its lease shows a door at work, and nothing is told yet.

        Raises:
            DropAtWorkError: A door is acting on the table's location.
        """
        store = table_claims.claim_store(self._settings)
        first = await self._read(partial(location_claims.read, store, evidence.location))
        names = [evidence.segments]
        if first is not None and first.claim.uuid == evidence.uuid and first.claim.released_at is None and first.claim.segments != evidence.segments:
            names.append(first.claim.segments)
        for name in names:
            resolved = await self._resolver.table_now(name)
            if resolved.location is not None and resolved.uuid == evidence.uuid:
                return False
        second = await self._read(partial(location_claims.read, store, evidence.location))
        now = await self._read(partial(location_claims.store_now, store, evidence.location))
        if (first.etag if first else None) != (second.etag if second else None) or (second is not None and second.claim.fenced_against(None, now)):
            raise DropAtWorkError(f"a door is at work on table {evidence.uuid}")
        at = trash.key(evidence.uuid)
        stored = (await self._read(partial(conditional_records.read_json_at, store.control_root, store.storage_options, at))).stored
        kept = trash.read(stored.record, at=at) if stored is not None else None
        # Whole seconds on both sides: a GET answers the record's stamp to the second, and the clock the door read as it
        # filed may be finer, so a record written in the filing's own second would otherwise sort before it. A tie counts as written since: that
        # can lose a dead door's event, never send a false one.
        since = stored is not None and kept is not None and not kept.is_residue and (filed_at is None or _second(stored.modified) >= _second(filed_at))
        return since == evidence.trashed

    async def _withdrawn(self, record: trash.TrashRecord, claim: location_claims.ClaimRead | None, *, withdrawing: bool) -> bool:
        """Withdraw ``record``, which a drop that never detached its table filed, under a fence on ``claim`` taken as read;
        ``False``, the drop not landed.

        Raises:
            DropAtWorkError: ``withdrawing`` is off, or the claim or the record changed since it was read.
        """
        if not withdrawing:
            raise WithdrawalLeftError(f"the trash record of table {record.uuid} is left for the relay to withdraw")
        store = table_claims.claim_store(self._settings)
        fenced = table_claims.DoorFence(location=record.location, token=uuid4().hex)
        if claim is not None:
            table, segments = claim.claim.table, claim.claim.segments
            fencing = partial(location_claims.fence, store, record.location, claim, table=table, segments=segments, token=fenced.token, is_gone=lambda _: False)
            try:
                await self._read(fencing)
            except location_claims.LocationHeldError, location_claims.ClaimChangedError:
                raise DropAtWorkError(f"the claim of table {record.uuid} changed while it was judged") from None
        try:
            withdrawn = await self._read(partial(trash.withdraw, store.control_root, store.storage_options, record, claims=store, token=fenced.token))
        finally:
            if claim is not None:
                await run_in_threadpool(table_claims.lift_fence, store, fenced)
        if not withdrawn:
            raise DropAtWorkError(f"the trash record of table {record.uuid} changed while it was judged")
        log.warning("drop_withdrawn", extra={"uuid": record.uuid, "drop": record.drop, "reason": "the drop never detached its table"})
        return False

    async def _read[T](self, read: Callable[[], T]) -> T:
        try:
            return await run_in_threadpool(read)
        except OSError as exc:
            raise store_refusal(exc, reading="whether a filed change landed", so="nothing was sent") from exc

    async def publish(self, *owed: OwedEvent | None) -> None:
        """Publish what each row ``owed`` holds: a control event through the control lane's emitter, a lineage marker
        through the process's publisher of owed rows; with no publisher it stays owed for the relay. Never raises."""
        await self._control.send(*(event for event in owed if event is not None and event.topic == "control"))
        markers = [event for event in owed if event is not None and event.topic == "lineage"]
        if markers and self._publisher is not None:
            await self._publisher.send(*markers)

    async def mark_sent(self, filed: OwedEvent | None, announcement: Announcement) -> OwedEvent | None:
        """Mark ``announcement``'s row owed once its change is made, in a transaction of its own: the row ``filed`` holding
        what the door filed, or else the event as the door sends it (sealed again, under the filed id), marked owed where a
        row of its id stands intended and owed now where none stands.

        Raises:
            Exception: Whatever kept the row from being marked; it stays as it was, for the relay to judge.
        """
        if filed is not None:
            async with self._database.writing() as session:
                if (owed := await events_owed.mark_owed(session, filed.event_id, body=filed.body)) is not None:
                    return owed
        # Sealed again where the door sends what it did not file (a count it learned), under the filed id, and where its
        # row is gone (the relay judged it unlanded while the change was still in flight): owed anew.
        sealed = await self._seal(announcement, naming=True)
        async with self._database.writing() as session:
            return await _owed(session, sealed if isinstance(sealed, OwedEvent) else None)

    async def mark_in(self, session: AsyncSession, filed: OwedEvent | None, announcement: Announcement) -> OwedEvent | None:
        """Mark ``announcement``'s row owed in ``session``'s transaction, the one that makes its change, as :meth:`mark_sent`
        does, sealing it with no read of the store.

        Raises:
            ControlEventUnsignedError: The event cannot be signed.
        """
        if filed is not None and (owed := await events_owed.mark_owed(session, filed.event_id, body=filed.body)) is not None:
            return owed
        sealed = await self._seal(announcement, naming=False)
        return await _owed(session, sealed if isinstance(sealed, OwedEvent) else None)

    async def send_direct(self, marker: LineageMarker) -> None:
        """Send ``marker`` as the lineage emitter sends a write's event, filed nowhere; never raises."""
        await self._lineage.emit_write(
            table_id=fga_ids.canonical_object_id(marker.segments),
            namespace=fga_ids.parent_namespace_id(marker.segments) or "",
            author=marker.author,
            version=None,
            operation=marker.operation,
            fields=_marker_fields(marker),
        )


class _FiledAs(BaseModel):
    """One announcement as its door filed it: the row's event, or none where its lane is off or it is sent directly."""

    model_config = ConfigDict(frozen=True)

    announcement: Announcement
    event: OwedEvent | None
    direct: bool = False


class Filing:
    """What a door filed, which it sends through: each announcement as one event with what an earlier request filed of
    the same change, where one did. A control announcement whose change is a row of the catalog's database is marked owed
    in that change's transaction (:meth:`owe`) and sent once it committed (:meth:`sent`); every other is marked owed and
    sent once its change is made (:meth:`send`)."""

    def __init__(self, announcer: Announcer, filing: UUID, *, reused: Mapping[str, FiledEvent], filed: Mapping[str, _FiledAs], ended: frozenset[str]) -> None:
        self._announcer = announcer
        self._filing = filing
        self._reused = reused
        self._ended = ended
        self._filed = filed
        self._tried: set[str] = set()

    def untried(self) -> list[str]:
        """The rows this filing wrote for a change of its own whose send the door never tried. A row filed under an
        earlier request's id is not among them: that request may have made the change, which the relay judges. One whose
        earlier row this door itself judged not landed and deleted before it filed is this door's alone again."""
        reused = {earlier.event.event_id for earlier in self._reused.values()} - self._ended
        return [
            filed.event.event_id
            for filed in self._filed.values()
            if filed.event is not None and filed.event.event_id not in self._tried and filed.event.event_id not in reused
        ]

    def of(self, announcement: Announcement) -> Announcement:
        """``announcement`` as this filing sends it: under an earlier request's id where that request filed the same change.
        A door may send its event with what it learned making the change (a count), under the id it filed."""
        return _as_filed(announcement, self._reused)

    def _filed_as(self, announcement: Announcement) -> tuple[Announcement, _FiledAs | None]:
        """``announcement`` as filed, and how the door filed it where it sends it exactly as filed."""
        sent = self.of(announcement)
        filed = self._filed.get(announcement_intents.identity(sent))
        return sent, filed if filed is not None and filed.announcement == sent else None

    async def send(self, announcement: Announcement) -> None:
        """Mark ``announcement``'s row owed, as the door sends it, and publish what the row holds; one this filing did not
        file (a tuple the change reached that its filing did not name) is owed now in a transaction of its own. Never
        raises: the change is made, and a row whose mark failed stays intended, for the relay to judge."""
        sent, filed = self._filed_as(announcement)
        if filed is not None and filed.direct and isinstance(sent.message, LineageMarker):
            await self._announcer.send_direct(sent.message)
            return
        if filed is not None and filed.event is None:
            return
        if filed is not None and filed.event is not None:
            self._tried.add(filed.event.event_id)
        try:
            owed = await self._announcer.mark_sent(filed.event if filed is not None else None, sent)
        except Exception as exc:  # noqa: BLE001 — after the change: whatever kept the row from being owed is never the request's
            log.warning("event_owed_not_marked", extra={"filing": str(self._filing), "error": bounded(f"{type(exc).__name__}: {exc}")}, exc_info=exc)
            return
        await self._announcer.publish(owed)

    async def owe(self, session: AsyncSession, announcement: Announcement) -> OwedEvent | None:
        """Mark the control event ``announcement`` files owed in ``session``'s transaction, the one that makes its change,
        as the door sends it; ``None`` where emission is off. A transaction that rolls back leaves the row intended, for
        the relay to judge.

        Raises:
            TypeError: ``announcement`` files a lineage marker, which a row of this transaction does not carry.
            ControlEventUnsignedError: The event cannot be signed.
        """
        sent, filed = self._filed_as(announcement)
        if not isinstance(sent.message, ControlMessage):
            raise TypeError(f"only a control announcement is owed in its change's transaction, not a {type(sent.message).__name__}")
        if filed is not None and filed.event is None:
            return None
        if filed is not None and filed.event is not None:
            self._tried.add(filed.event.event_id)
        return await self._announcer.mark_in(session, filed.event if filed is not None else None, sent)

    async def sent(self, *owed: OwedEvent | None) -> None:
        """Publish what :meth:`owe` marked owed, once its transaction committed."""
        await self._announcer.publish(*owed)

    async def send_grant_changes(
        self, filed: Mapping[TupleKey, Announcement], changed: Iterable[fga_writes.ClientTuple], *, action: GrantAction, actor: str | None, reason: str
    ) -> None:
        """Announce each tuple of ``changed`` naming someone as the door filed it; a tuple the door's change reached that
        its filing did not name, one written between the door's read and its change, is announced as built now."""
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
    """A table's lifecycle marker as the lineage emitter would publish it, signed and enveloped and published nowhere;
    ``None`` where it goes unannounced.

    Raises:
        UnsignedMarkerError: The catalog signs and would leave this marker unsigned (it names no author).
        SigningKeyUnavailableError: The catalog signs and does not hold its key.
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
    """The row ``intended`` under ``sealed``'s id marked owed holding it, or else ``sealed`` owed now: one event id is one
    row, and what is answered is what that row holds (nothing for a row sent, refused or another filing's still)."""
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
    """What a door files before it adds (``grant_added``) or revokes (``grant_revoked``) ``tuples``: one announcement per
    tuple naming someone a notifier can address (``fga_ids.names_someone``), keyed by the tuple, each landed when OpenFGA holds
    the tuple, or holds it no longer."""
    return {(t.object, t.relation, t.user): _grant_change(t, action=action, actor=actor, reason=reason) for t in tuples if fga_ids.names_someone(t.user)}


class RoleEnding(BaseModel):
    """What a door files before it ends a role: the role's end, owed with the delete of its row, and each grant the end
    takes away."""

    model_config = ConfigDict(frozen=True)

    ended: Announcement
    grants: dict[TupleKey, Announcement]

    def announcements(self) -> list[Announcement]:
        return [self.ended, *self.grants.values()]

    def owing(self, filing: Filing) -> Callable[[AsyncSession], Awaitable[OwedEvent | None]]:
        """What owes the role's end in the transaction that deletes its row (`role_grants.end_role`'s ``owe``)."""
        return partial(filing.owe, announcement=self.ended)

    async def send(self, filing: Filing, removed: Iterable[fga_writes.ClientTuple], *, owed: OwedEvent | None, actor: str | None, reason: str) -> None:
        """Publish the role's end ``owed`` with its row's delete, and announce each grant ``removed`` took, as filed."""
        await filing.sent(owed)
        await filing.send_grant_changes(self.grants, removed, action="grant_revoked", actor=actor, reason=reason)


async def role_ending(client: OpenFgaClient | None, role: RoleRecord, *, actor: str | None, reason: str) -> RoleEnding:
    """What ending ``role`` will announce, read as its end will read it (``role_grants.end_role``): the tuples naming the
    role and those on it. With ``client`` ``None`` (authorization off) its end takes no grant.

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


def grant_announcement(
    t: fga_writes.ClientTuple,
    *,
    action: GrantAction,
    actor: str | None,
    object_name: str | None = None,
    object_uuid: str | None = None,
    namespace_uuid: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> Announcement:
    """The control event a door announces adding (``grant_added``) or revoking (``grant_revoked``) ``t``, landed when OpenFGA
    holds the tuple, or holds it no longer; ``extra`` adds to the relation and subject every grant event names."""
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
    """This request's :class:`Announcer`. Its lineage emitter is the app's own, unbound to the request: a marker carries the
    originator its filing request claimed, whichever request sends it. The headers are read off the request, so no door
    gains a documented parameter by announcing."""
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
