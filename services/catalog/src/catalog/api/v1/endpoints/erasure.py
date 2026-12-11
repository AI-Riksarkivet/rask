"""The erasure doors: an obligation recorded, a bring-your-own job's work verified, the open ones listed ([[LH-073]], [[LH-493]]).

**AN ERASURE IS AN OBLIGATION THE CATALOG VERIFIES, NOT A REWRITE IT RUNS** (ADR 0163). The record door checks the
predicate and records the obligation; it commits nothing. A bring-your-own job holding `writer` and `maintainer`
deletes the subject's rows by row id, compacts the fragments that held them and rebuilds every user index on its own
compute, each commit judged at `version/create` (ADR 0162). The verification door judges what the job left on bytes
(`catalog.services.erasure.verify`), drops the tags pinning the subject, reclaims the history nothing pins any more, and
releases the obligation only when every head is clean and nothing but a scheduled pin release keeps a residual
(ADR 0138). The release waits on the catalog's own reading of storage, never on the job's word.

**AND ON EVERY TABLE DERIVED FROM IT** ([[LH-332]], ADR 0178). The verification names each table the catalog's provenance
records as derived from the erased one, by uuid, and holds the obligation open until each holds an obligation following it,
recorded on that table's own erasure door with ``follows`` and a predicate of its own
(:mod:`catalog.services.erasure_derived`). A reader is shown the uuid only of a derived table they may see, as the
downstream door shows them one; the rest are counted.

**THE DOORS MOUNT UNDER `/management/v1`, not `/v1`** ([[LH-021]], ADR 0156): an erasure is rask's operation, not a Lance
namespace one, and `tests/integration/test_spec_conformance.py` fails on a rask route on a spec prefix.

WHY ERASURE IS ITS OWN VERB RATHER THAN A FLAG ON DELETE. `delete_from_table` removes rows from ONE ref and is a data
operation a writer performs routinely. An erasure removes a subject from every ref the catalog serves, drops the tags
pinning the versions that held them, and reclaims history, a destruction of the table's past at the owner rung; and the
two differ in what they must REPORT: a delete answers with a version, an erasure with what it could not reach.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Annotated
from uuid import uuid4

import lance
from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import ClockDep, ControlEmitterDep, DatabaseDep, DoorTableDep, FgaClientDep, SettingsDep, StorageOptionsDep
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
from lakehouse.records.history_fences import TableHistory
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


#: The table-scoped doors. `/management/v1` mirrors the spec's own `/v1` versioning so a management client can be
#: versioned independently of the catalog spec it sits beside.
table_router = APIRouter(prefix="/management/v1/table", tags=["erasure"])

#: The obligations listed across tables, as `GET /management/v1/maintenance/due` lists due work.
obligations_router = APIRouter(prefix="/management/v1/erasures", tags=["erasure"])


#: Every ``user:`` subject holding ``owner`` on a ``table:<id>`` object.
type TableOwners = Callable[[str], Awaitable[list[str]]]


def get_table_owners(client: FgaClientDep, settings: SettingsDep) -> TableOwners:
    """The table's owners as the FGA model resolves them (a direct grant, a role's assignees, an owner of a
    container above it), or nobody when authorization is off: there is then no owner to tell."""

    async def _owners(object_id: str) -> list[str]:
        if (wired := decisions.wired(settings, client)) is None:
            return []
        return await fga_reads.list_fga_users(wired, relation="owner_effective", obj=object_id)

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
    branch: Annotated[str | None, Query(description="IGNORED: an erasure covers every ref by construction, so naming one would narrow it.")] = None,
) -> ErasureObligationView:
    """Record an erasure obligation for every row matching the predicate on every ref; 202 with the obligation.

    Owner-gated (``can_drop``): the erasure it starts destroys history, which is a stronger claim than the drop rung
    guards, and there is no rung above it.

    It commits no data. The predicate is planned on main first, so one Lance refuses answers 400 and one the store
    cannot plan answers 503, with nothing recorded. Every ref is disarmed ([[LH-245]]): `version/create` refuses a
    commit whose manifest config arms Lance's auto-cleanup, so the job's commits on an armed ref would all be refused.
    The obligation keeps the predicate's digest, never the predicate, and is due the chart's
    `erasure.deadlineDays` from now; it is listed on `GET /management/v1/erasures` and released by
    `POST /management/v1/table/{id}/erasure/{obligation_id}/verify`.

    ``follows`` names the obligation, on a table this one was derived from, that this one follows ([[LH-332]]), which its
    verification holds open until every table derived from its table holds one; one naming no recorded obligation answers
    400 with nothing recorded.

    ``branch`` is accepted and IGNORED rather than refused, and the description says so on the wire. Refusing would
    suggest a per-ref erasure exists; honouring it would let a caller believe they had erased a subject when they had
    narrowed the obligation to one ref.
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
    # One record per ref the obligation covers, at the head it was recorded against: "was this subject's erasure
    # owed on that branch" is answered from the trail alone, as each ref is a surface the verification judges apart.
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
        await _purge_hidden_branches(settings, database, so, table_uuid=table_uuid, subject=caller_subject(token), telling=telling)
    except Exception as exc:  # noqa: BLE001 — the obligation stands and its trail is written; the verification purges again and settles only once it has
        log.warning("erasure_hidden_branches_not_purged", extra={"obligation": obligation.obligation_id, "table_uuid": table_uuid, "error": str(exc)[:300]})
    return obligation.view(now, table=canonical, hidden=())


async def _purge_hidden_branches(
    settings: Settings, database: Database, so: StorageOptions, *, table_uuid: str, subject: str | None, telling: hidden_branches.Telling
) -> None:
    """Delete for good every branch of the table a recoverable delete keeps hidden ([[LH-429]]): its bytes may hold the
    subject, no ref names them for the job or the verification to judge, and a restore would bring them back. A hide a
    stopped delete left owed is completed first and announced as ``telling`` says.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
        ConcurrentModificationError: Other work holds the table's history.
    """
    purged = await run_in_threadpool(
        partial(hidden_branches.purge_all, table_claims.control_root(settings), so, database, table_uuid=table_uuid, telling=telling)
    )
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
    """Verify what the bring-your-own job left, and release the obligation when nothing but a scheduled release remains.

    Maintainer-gated (``can_maintain``): the job that rewrites holds it, and so does the table's owner. The caller
    supplies nothing the verification trusts but the predicate, and only once its digest matches the obligation's:
    a predicate nothing matches would verify clean, so one other than the requester's is refused 400. An obligation
    of another table, or one already released, answers 409.

    **THE RESPONSE IS THE POINT, and a 200 is not the answer.** `report.settled` is True only when every ref's head
    is clean on bytes (no row that answers, none behind a deletion vector, no index segment the catalog cannot prove:
    one committed since the obligation was recorded never proves itself, so the job drops its indexes and rebuilds
    them after the release) and every residual left is held by the refs `report.pinned_by` names and nothing else. The obligation
    is then released and, when anything pins a residual, the release of it is scheduled (ADR 0138): the requester and
    each table owner receive a targeted `erasure_release_scheduled` event. Otherwise the obligation stays open and
    `obligation.open_surfaces` names every surface the job still owes or the catalog could not settle.

    Each tag it drops is announced as the tag door announces a deletion, a `table_tag_deleted` control event naming the
    tag, the ref it pinned and this obligation, and `report.untagged` lists them.

    Every table the catalog's provenance records as derived from this one is a `derived:<uuid>` surface, open until an
    obligation recorded on it follows this one ([[LH-332]]): this predicate cannot judge another table's columns. A derived
    table the caller may not see (``can_get_metadata``) is left out of both the report and the obligation they are shown,
    and those of them holding it open are counted in one `derived` surface.

    `report.complete` is evidence about every retained version of every ref, and about nothing else: a data file no
    version references that is younger than 7 days, an aborted write's residue, is neither reclaimed nor probed,
    because Lance keeps it as possibly an in-flight write's (`lance_docs/lance/guide/read_and_write.md` cleanup_old_versions
    `delete_unverified`).
    """
    segments = parse_identifier(id)
    canonical = fga_ids.canonical_object_id(segments)
    control_root, control_options = context.settings.registry_root, context.settings.storage_options()
    async with database.reading() as session:
        obligation = await erasure_obligations.read(session, obligation_id)
    table_uuid = table.resolved.require_uuid()
    dataset = await run_in_threadpool(table.open, so)
    erasure_obligations.require_verifiable(obligation, table_uuid=table_uuid, location=str(dataset.uri), predicate=body.predicate)
    # Only for a verification admitted above: one hidden since the record raced the record's own purge.
    telling = await hidden_branches.telling(control, table_uuid=table_uuid, table_name=fga_ids.canonical_object_id(segments), actor=actor_of(context.token))
    await _purge_hidden_branches(context.settings, database, so, table_uuid=table_uuid, subject=caller_subject(context.token), telling=telling)
    # Each tag the verification may drop is announced as the tag door announces a deletion ([[LH-332]]): untargeted,
    # naming the tag and the ref it pinned, beside the obligation whose verification dropped it. FILED BEFORE THE DROPS
    # (ADR 0205), one per tag standing, landed once that tag is gone from the table's refs (`RefAt`); the door sends those
    # the report names, a tag it kept is never announced gone, a verification refused before it touched anything (a
    # predicate Lance refuses) withdraws them, and one that stops part-way leaves its filings for the catalog's relay to
    # judge against the refs.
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
                history=TableHistory(control_root=control_root, storage_options=control_options, table_uuid=table_uuid),
                derived=partial(erasure_derived.judge, context.settings, database, so, obligation=obligation),
            )
        for dropped in report.untagged:
            if (announcement := untagging.get(dropped.tag)) is not None:
                await filing.send(announcement)
    # The events name the table as it is named now, which a rename since the request changed; its owners are found on
    # its uuid, which no rename changes.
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
    """What a verification's tag deletions are announced as: the table's uuid and name, who asked, under which obligation."""

    table_uuid: str
    canonical: str
    actor: str | None
    obligation_id: str


async def _untag_filings(dataset: lance.LanceDataset, so: StorageOptions, segments: list[str], *, untagging: _Untagging) -> dict[str, Announcement]:
    """Each tag standing on ``dataset``, by name, as its deletion is announced: a ``table_tag_deleted`` naming the tag and
    the ref it pins (as the tag door's delete names it), landed once no tag of that name and incarnation stands at the table's location."""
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
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    page_token: Annotated[str | None, Query(description="Continue after this obligation (the previous page's `page_token`).")] = None,
) -> ErasureObligations:
    """The erasure obligations, open and released, listed to a caller holding ``can_maintain`` on each one's table, the
    earliest deadline first: what each still owes, whether it is overdue, and the release it scheduled. Each names its
    table as the table is named now, which a rename since the request changed; one whose table is gone, its bytes with
    it, is listed to nobody. A derived table the caller may not see is counted, never named, as the verification shows it."""

    async def fetch(after: str | None, size: int) -> list[tuple[str, ErasureObligation]]:
        async with database.reading() as session:
            found = await erasure_obligations.page(session, after=ListingKey.parsed(after) if after else None, size=size)
        return [(ListingKey.of(obligation).token(), obligation) for obligation in found]

    # Read a page's worth at a time in the listing's order, and named and judged on the uuid each obligation records
    # ([[LH-524]]) only as the page fills, so a page costs about the obligations it serves or passes over.
    listed, next_token = await visible_pages.named_record_page(
        decisions.authorization(context),
        database,
        relation="can_maintain",
        fetch=fetch,
        kept_by=lambda obligation: table_claims.TableRecord(location=obligation.location, uuid=obligation.table_uuid),
        page_token=page_token,
        limit=limit,
    )
    now = clock()
    hidden = await _hidden_derived(
        [surface for _, obligation in listed for surface in obligation.open_surfaces],
        context=context,
        late=[key for _, obligation in listed for key in obligation.late_derived],
    )
    return ErasureObligations(obligations=[obligation.view(now, table=name, hidden=hidden) for name, obligation in listed], page_token=next_token)


async def _hidden_derived(surfaces: Sequence[SurfaceResult], *, late: Sequence[str], context: AuthzContext) -> frozenset[str]:
    """The derived tables ``surfaces`` and the ``late`` derived tables name that the caller may not see: none with
    authorization off, else every one the caller holds no ``can_get_metadata`` on, the rung the downstream door asks to
    show one."""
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
    """Record what ``report`` found on ``obligation`` and answer it as it then stands, ``report.release`` set to the
    release it holds.

    Released when it settled, with the release of what pins its residual written and each person's notice owed in the
    same transaction, so the obligation is released with its release recorded and its people told, or none of it is. A
    verification that found the obligation released by another answers the release that one scheduled.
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
    """The release a verification schedules, and the notice each person it tells is owed."""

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
    """ADR 0138: the release of what ``pinned_by`` names under the obligation's id, and the notice to its requester and
    each of the table's owners, named before the verification's transaction opens.

    Owners that cannot be read are a failed `notice` surface, and the requester is still told.
    """
    try:
        holders = [subject for subject in await owners(obligation.object_id) if subject.startswith("user:")]
    except Exception as exc:  # noqa: BLE001 — the requester is told whether or not the owners can be read
        # The failure's own text goes to the log only: the report is answered and stored for every maintainer of the table.
        log.warning("erasure_owners_unread", extra={"table": report.table, "error": str(exc)})
        report.surfaces.append(SurfaceResult(surface="notice", outcome="failed", detail="the table's owners could not be read, so only the requester is told"))
        holders = []
    requester = obligation.requested_by
    # `requested_by` is the requester's OpenFGA user, the form the owners are listed in and a notice names its subject in,
    # so the requester is told as recorded and named once when they also own the table ([[LH-608]]).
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
    """The verification's handle: the LOCATION the obligation was recorded on, not the id resolved again, so the
    evidence cannot come from anywhere else; on a session no request has read through, because the shared one can
    answer a version whose files the reclaim just deleted (see `erasure.verify`)."""
    return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())
