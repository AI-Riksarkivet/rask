"""The endpoints that record an erasure obligation, verify the work done for it, and list the obligations.

The catalog rewrites no data itself (ADR 0163): the caller's job deletes and compacts, and the verification judges the
bytes it left. The obligation is released on the catalog's own reading of storage, never on the job's word.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Annotated, Final
from uuid import uuid4

import lance
from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from lance_namespace import ServiceUnavailableError
from pydantic import BaseModel

from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import ClockDep, ControlEmitterDep, DatabaseDep, DoorTableDep, FgaClientDep, SettingsDep, StorageOptionsDep
from catalog.api.pagination import ListingTokensDep
from catalog.api.security import CurrentToken, actor_of
from catalog.core.config import CatalogMaintenanceSettings, Settings
from catalog.core.identifiers import parse_identifier
from catalog.core.namespace import disarm_every_ref
from catalog.schemas import ErasureRequest, ErasureVerifyRequest
from catalog.services import erasure, erasure_derived, erasure_obligations, erasure_release, table_claims
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from catalog.services.erasure import ErasureReport, PinRelease, SurfaceResult
from catalog.services.erasure_obligations import ErasureObligation, ErasureObligations, ErasureObligationView, ErasureVerification, ListingKey
from catalog.services.erasure_release import ReleaseRecord
from catalog.services.owed_control import CatalogControl
from catalog.services.tables import hidden_branches, versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_reads
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.records.history_holds import TableHistory
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


table_router = APIRouter(prefix="/management/v1/table", tags=["erasure"])
obligations_router = APIRouter(prefix="/management/v1/erasures", tags=["erasure"])

#: What this listing's page tokens are sealed for.
_LISTING: Final = "erasures"


#: Answers every `user:` subject that owns the given `table:` object.
type TableOwners = Callable[[str], Awaitable[list[str]]]


def get_table_owners(client: FgaClientDep, settings: SettingsDep) -> TableOwners:
    """The lookup of a table's owners, through roles and the containers above it; nobody with authorization off.

    A list OpenFGA stopped at its deadline raises `ServiceUnavailableError`, as an outage does: the notices go to whom it
    names.
    """

    async def _owners(object_id: str) -> list[str]:
        if (wired := decisions.wired(settings, client)) is None:
            return []
        listing = await fga_reads.list_fga_users(wired, relation="owner_effective", obj=object_id, deadline_seconds=settings.fga_list_deadline_seconds)
        if listing.timed_out:
            raise ServiceUnavailableError("OpenFGA stopped listing the table's owners at its deadline")
        return listing.users

    return _owners


TableOwnersDep = Annotated[TableOwners, Depends(get_table_owners)]


@table_router.post("/{id}/erasure", status_code=202)
async def erase_subject(
    *,
    id: str,
    body: ErasureRequest,
    table: DoorTableDep,
    settings: SettingsDep,
    database: DatabaseDep,
    so: StorageOptionsDep,
    clock: ClockDep,
    control: ControlEmitterDep,
    token: CurrentToken = None,
    branch: Annotated[str | None, Query(description="Ignored: an erasure always covers main and every branch.")] = None,  # noqa: ARG001
) -> ErasureObligationView:
    """Record the obligation to erase every row that matches a predicate, on main and every branch.

    Requires `can_drop`. No row is deleted here: run your own job, which deletes the rows, compacts the fragments that held
    them and drops the table's indexes, then call `POST /management/v1/table/{id}/erasure/{obligation_id}/verify`, and
    rebuild the indexes once the obligation is released. The obligation keeps a digest of the predicate and never the
    predicate itself, so keep it: the verification needs the same text. Open obligations are listed with their deadline at
    `GET /management/v1/erasures`.

    Two things change at once. Every `lance.auto_cleanup.*` config key is removed from every branch, because the job's
    commits would be refused with one set. Every deleted branch that could still be restored is deleted for good, because
    its files may hold the rows.

    `follows` names an obligation on a table this one was derived from, which stays open until every derived table has an
    obligation following it.

    A predicate Lance cannot parse, and a `follows` that names no obligation, are refused with 400. If the store cannot be
    read the answer is 503. Either way no obligation is recorded.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    table_uuid = table.resolved.require_uuid()
    if body.follows is not None:
        async with database.reading() as session:
            await erasure_obligations.require_followable(session, body.follows)
    dataset = await run_in_threadpool(table.open, so)
    await run_in_threadpool(erasure.plan, dataset, body.predicate)
    dataset = await run_in_threadpool(disarm_every_ref, dataset, segments)
    now = clock()
    obligation = ErasureObligation(
        obligation_id=uuid4().hex,
        table=canonical,
        table_uuid=table_uuid,
        location=str(dataset.uri),
        predicate_digest=erasure_obligations.digest(body.predicate),
        retain_days=body.retain_days,
        refs=await run_in_threadpool(erasure.ref_heads, dataset),
        requested_by=actor_of(token),
        requested_at=now,
        deadline=now + timedelta(days=settings.erasure_deadline_days),
        follows=body.follows,
    )
    async with database.writing() as session:
        await erasure_obligations.record(session, obligation)
    audit(
        AuditAction.ERASURE_OBLIGATION_RECORDED,
        AuditOutcome.SUCCESS,
        subject=caller_subject(token),
        resource=obligation.object_id,
        obligation=obligation.obligation_id,
        deadline=obligation.deadline.isoformat(),
    )
    # One audit record per branch, so that the trail alone tells whether the erasure was owed on it.
    for ref, head in obligation.refs.items():
        audit(
            AuditAction.ERASURE_REF_OBLIGED,
            AuditOutcome.SUCCESS,
            subject=caller_subject(token),
            resource=obligation.object_id,
            obligation=obligation.obligation_id,
            ref=ref,
            version=head,
        )
    try:
        telling = await hidden_branches.telling(control, table_uuid=table_uuid, table_name=canonical, actor=actor_of(token))
        await _purge_hidden_branches(database, so, table_uuid=table_uuid, subject=caller_subject(token), telling=telling)
    except Exception as exc:  # noqa: BLE001 — the obligation stands and its trail is written; the verification purges again and settles only once it has
        log.warning(
            "erasure_hidden_branches_not_purged", extra={"obligation": obligation.obligation_id, "table_uuid": table_uuid, "error_type": type(exc).__name__}
        )
    return obligation.view(now, table=canonical, hidden=())


async def _purge_hidden_branches(database: Database, so: StorageOptions, *, table_uuid: str, subject: str | None, telling: hidden_branches.Telling) -> None:
    """Delete for good every deleted branch the trash still keeps.

    Its files may hold the erased rows, neither the job nor the verification can see them, and a restore would bring them
    back. A delete that stopped part-way is completed first and announced as `telling` says.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        ConcurrentModificationError: Other work holds the table's history.
    """
    purged = await run_in_threadpool(partial(hidden_branches.purge_all, so, database, table_uuid=table_uuid, telling=telling))
    for branch in purged:
        audit(AuditAction.ERASURE_HIDDEN_BRANCH_PURGED, AuditOutcome.SUCCESS, subject=subject, resource=fga_ids.table_object(table_uuid), branch=branch)


@table_router.post("/{id}/erasure/{obligation_id}/verify")
async def verify_erasure(
    *,
    id: str,
    obligation_id: str,
    body: ErasureVerifyRequest,
    table: DoorTableDep,
    context: AuthzContextDep,
    so: StorageOptionsDep,
    control: ControlEmitterDep,
    announcer: AnnouncerDep,
    owners: TableOwnersDep,
    database: DatabaseDep,
    clock: ClockDep,
) -> ErasureVerification:
    """Check the table's stored files for the erased rows, and release the obligation when they are gone.

    Requires `can_maintain`. Send the predicate the obligation was recorded with; another one is refused with 400. An
    obligation of another table, or one already released, is refused with 409.

    A 200 does not mean the erasure is done: read `report.settled`. It is true when no branch's current version holds the
    rows, deleted rows and indexes included, and whatever is left in older versions is held only by the tags and branches
    `report.pinned_by` names. The obligation is then released. If anything is still held, the release of what holds it is
    scheduled, and the requester and each owner of the table are named in an `erasure_release_scheduled` event.
    Otherwise the obligation stays open and `obligation.open_surfaces` names what is still owed. An index built after the
    obligation was recorded always keeps it open, so drop the table's indexes and rebuild them after the release.

    The call deletes the tags that hold the rows, lists them in `report.untagged` and announces each as deleted. It also
    deletes the old versions nothing holds any more.

    Each table derived from this one is a surface `derived:<uuid>`, open until an obligation recorded on that table
    follows this one. Derived tables the caller may not see are not named, only counted in one surface `derived`.

    `report.complete` covers every version kept on every branch. A data file that no version names and that is younger
    than 7 days is not checked, because it may belong to a write still running.
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    async with database.reading() as session:
        obligation = await erasure_obligations.read(session, obligation_id)
    table_uuid = table.resolved.require_uuid()
    dataset = await run_in_threadpool(table.open, so)
    erasure_obligations.require_verifiable(obligation, table_uuid=table_uuid, location=str(dataset.uri), predicate=body.predicate)
    # A branch deleted while the obligation was being recorded may have missed that purge.
    telling = await hidden_branches.telling(control, table_uuid=table_uuid, table_name=fga_ids.canonical_object_id(segments), actor=actor_of(context.token))
    await _purge_hidden_branches(database, so, table_uuid=table_uuid, subject=caller_subject(context.token), telling=telling)
    # An announcement is filed for every tag before any is dropped (ADR 0205). Those the report names are sent. If the
    # verification stops part-way, the relay judges the rest by whether each tag is gone.
    untagging = await _untag_filings(
        dataset, so, segments, untagging=_Untagging(table_uuid=table_uuid, canonical=canonical, actor=actor_of(context.token), obligation_id=obligation_id)
    )
    async with announcer.announcing(door="verify_erasure", target=fga_ids.table_object(table_uuid), announcements=list(untagging.values())) as filing:
        async with filing.changing():
            report = await run_in_threadpool(
                erasure.verify,
                dataset,
                reopen=partial(_open_cold, dataset.uri, so),
                storage_options=so,
                table=canonical,
                predicate=body.predicate,
                retention=timedelta(days=obligation.retain_days),
                trusted=obligation.refs,
                history=TableHistory(database=database, table_uuid=table_uuid),
                derived=partial(erasure_derived.judge, context.settings, database, so, obligation=obligation),
            )
        for dropped in report.untagged:
            if (announcement := untagging.get(dropped.tag)) is not None:
                await filing.send(announcement)
    # The table may have been renamed since the request.
    current = obligation.model_copy(update={"table": canonical})
    standing = await _settled(report, current, settings=context.settings, database=database, control=control, owners=owners, now=clock())
    audit(
        AuditAction.ERASURE_OBLIGATION_VERIFIED,
        AuditOutcome.SUCCESS,
        subject=caller_subject(context.token),
        resource=obligation.object_id,
        obligation=obligation_id,
        state=standing.state,
        open_surfaces=",".join(surface.surface for surface in standing.open_surfaces),
    )
    hidden = await _hidden_derived([*report.surfaces, *standing.open_surfaces], context=context, late=standing.late_derived)
    shown = report.model_copy(update={"surfaces": erasure.shown(report.surfaces, hidden=hidden)})
    return ErasureVerification(obligation=standing.view(clock(), table=canonical, hidden=hidden), report=shown)


class _Untagging(BaseModel):
    """What the announcements of a verification's tag deletions share."""

    table_uuid: str
    canonical: str
    actor: str | None
    obligation_id: str


async def _untag_filings(dataset: lance.LanceDataset, so: StorageOptions, segments: list[str], *, untagging: _Untagging) -> dict[str, Announcement]:
    """The `table_tag_deleted` announcement of each tag on the dataset, by tag name.

    Each counts as true once that very tag is gone; a tag made again under the same name does not count.
    """
    return await run_in_threadpool(_untag_announcements, dataset, so, segments, untagging=untagging)


def _untag_announcements(dataset: lance.LanceDataset, so: StorageOptions, segments: list[str], *, untagging: _Untagging) -> dict[str, Announcement]:
    location = str(dataset.uri)
    pinned: dict[str | None, dict[str, str]] = {}
    announcements: dict[str, Announcement] = {}
    for name, entry in dataset.tags.list().items():
        branch = entry.get("branch") if isinstance(entry, dict) else None
        if branch not in pinned:
            pinned[branch] = versions.tag_event_ref(location, so, segments, branch=branch)
        event = CatalogControlEvent(
            action="table_tag_deleted",
            object_type="table",
            object_id=fga_ids.table_object(untagging.table_uuid),
            object_name=untagging.canonical,
            actor=untagging.actor,
            extra={"tag": name, **pinned[branch], "obligation_id": untagging.obligation_id},
        )
        gone = RefAt(location=location, ref="tag", name=name, gone=True, identifier=versions.tag_incarnation(entry))
        announcements[name] = Announcement(evidence=gone, message=ControlMessage(event=event))
    return announcements


@obligations_router.get("")
async def list_erasure_obligations(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    clock: ClockDep,
    tokens: ListingTokensDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    page_token: Annotated[str | None, Query(description="Continue where the previous page ended (its `page_token`).")] = None,
) -> ErasureObligations:
    """The erasure obligations, open and released, a page at a time, the earliest deadline first.

    Each says what is still owed, whether it is overdue, and the release it scheduled. An obligation is listed when the
    caller holds `can_maintain` on its table, under the table's current name; one whose table is gone is not listed.
    Derived tables the caller may not see are counted, not named. A page may be short, or empty, while more obligations
    follow: read on while the answer has a `page_token`.
    """

    async def fetch(after: ListingKey | None, size: int) -> list[tuple[ListingKey, ErasureObligation]]:
        async with database.reading() as session:
            found = await erasure_obligations.page(session, after=after, size=size)
        return [(ListingKey.of(obligation), obligation) for obligation in found]

    listed, last = await visible_pages.named_record_page(
        decisions.authorization(context),
        database,
        relation="can_maintain",
        fetch=fetch,
        kept_by=lambda obligation: table_claims.TableRecord(location=obligation.location, uuid=obligation.table_uuid),
        after=tokens.read(_LISTING, page_token, ListingKey),
        limit=limit,
    )
    now = clock()
    hidden = await _hidden_derived(
        [surface for _, obligation in listed for surface in obligation.open_surfaces],
        context=context,
        late=[key for _, obligation in listed for key in obligation.late_derived],
    )
    return ErasureObligations(
        obligations=[obligation.view(now, table=name, hidden=hidden) for name, obligation in listed], page_token=tokens.seal(_LISTING, last)
    )


async def _hidden_derived(surfaces: Sequence[SurfaceResult], *, late: Sequence[str], context: AuthzContext) -> frozenset[str]:
    """The derived tables the surfaces and `late` name on which the caller lacks `can_get_metadata`."""
    keys = {key for surface in surfaces if (key := erasure.derived_key(surface.surface)) is not None} | set(late)
    if not keys:
        return frozenset()
    if (authz := decisions.authorization(context)) is None:
        return frozenset()
    allowed = await authz.batch_check("can_get_metadata", sorted(fga_ids.table_object(key) for key in keys))
    return frozenset(key for key in keys if not allowed.get(fga_ids.table_object(key)))


async def _settled(
    report: ErasureReport,
    obligation: ErasureObligation,
    *,
    settings: Settings,
    database: Database,
    control: CatalogControl,
    owners: TableOwners,
    now: datetime,
) -> ErasureObligation:
    """Record what the report found, and answer the obligation as it then stands. Sets `report.release`.

    The obligation's release, the scheduled release of what still holds the rows, and the notices are one transaction.
    When another verification released the obligation first, the answer holds the release that one scheduled.
    """
    scheduling = (
        await _scheduling(report, obligation, settings=settings, control=control, owners=owners, now=now) if report.settled and report.pinned_by else None
    )
    report.release = None if scheduling is None else _pin_release(scheduling.release, settings)
    async with database.writing() as session:
        settled = await erasure_obligations.settle(session, obligation.obligation_id, report=report, now=now)
        owed = []
        if settled.released_here and scheduling is not None:
            await erasure_release.schedule(session, scheduling.release)
            owed = [await control.owe(session, notice) for notice in scheduling.notices]
    await control.send(*owed)
    report.release = settled.obligation.release
    return settled.obligation


class _Scheduling(BaseModel):
    """The release a verification schedules, and the notices of it."""

    release: ReleaseRecord
    notices: list[CatalogControlEvent]


async def _scheduling(
    report: ErasureReport,
    obligation: ErasureObligation,
    *,
    settings: Settings,
    control: CatalogControl,
    owners: TableOwners,
    now: datetime,
) -> _Scheduling:
    """The release of what `report.pinned_by` names, and a notice for the requester and each owner of the table.

    Owners that cannot be read are added to the report as a failed `notice` surface; the requester is told either way.
    """
    try:
        holders = [subject for subject in await owners(obligation.object_id) if subject.startswith("user:")]
    except Exception as exc:  # noqa: BLE001 — the requester is told whether or not the owners can be read
        log.warning("erasure_owners_unread", extra={"table": report.table, "error_type": type(exc).__name__})
        report.surfaces.append(SurfaceResult(surface="notice", outcome="failed", detail="the table's owners could not be read, so only the requester is told"))
        holders = []
    requester = obligation.requested_by
    told = [requester] if requester else []
    notified = list(dict.fromkeys([*told, *sorted(holders)]))
    release = erasure_release.new_release(
        report.pinned_by,
        release_id=obligation.obligation_id,
        table=report.table,
        table_uuid=obligation.table_uuid,
        location=obligation.location,
        requested_by=requester,
        notified=notified,
        due_at=now + timedelta(days=settings.erasure_release_grace_days),
    )
    notices = [
        await control.named(
            CatalogControlEvent(
                action="erasure_release_scheduled",
                object_type="table",
                object_id=obligation.object_id,
                object_name=obligation.table,
                actor=requester,
                extra={"subject": subject, "release_id": release.release_id, "refs": release.refs, "due_at": release.due_at.isoformat()},
            )
        )
        for subject in notified
    ]
    return _Scheduling(release=release, notices=notices)


def _pin_release(record: ReleaseRecord, settings: CatalogMaintenanceSettings) -> PinRelease:
    return PinRelease(
        release_id=record.release_id,
        due_at=record.due_at,
        refs=record.refs,
        notified=record.notified,
        bound=erasure_release.completion_bound(record.due_at, settings.erasure_cleanup_window_days),
    )


def _open_cold(location: str, storage_options: StorageOptions) -> lance.LanceDataset:
    """Open the location the obligation was recorded on, in a Lance session of its own.

    The shared session's cache can answer a version whose files the verification just deleted.
    """
    return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())
