"""The endpoints maintenance reclaims the trash through.

Maintenance can neither write to the store nor revoke grants, so the catalog does each step and judges it on its own
reads. The router-wide authorization passes these paths, so the gate is this router's own dependency.
"""

from functools import partial
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from lance_namespace import InvalidInputError, InvalidTableStateError, NamespaceNotFoundError, TableNotFoundError
from pydantic import ValidationError

from catalog.api import announcing
from catalog.api.announcing import Announcer, AnnouncerDep, Filing
from catalog.api.authz import decisions, door_gates, object_grants
from catalog.api.authz.context import AuthzContext, AuthzContextDep
from catalog.api.dependencies import DatabaseDep, Resolver, ResolverDep, SettingsDep, VendorDep
from catalog.api.security import Caller, CurrentSubject, CurrentToken, actor_of
from catalog.core.identifiers import parse_identifier
from catalog.core.vending import reclaim_or_refuse, role_session_name
from catalog.schemas import CredentialResponse, VendedCredentials
from catalog.services import object_endings, trash_reclaim, trashing
from catalog.services.announcement_intents import Announcement
from lakehouse.database import Database
from lakehouse.events.cloud_events import CloudEvent, control_envelope
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids, fga_reads, fga_writes
from lakehouse.governed.audit import AuditAction, AuditOutcome, audit
from lakehouse.governed.door_caller import caller_subject
from lakehouse.lancekit.base_refs import decoded_path
from lakehouse.maintenance_doors import TrashEndRequest, TrashEndResponse, TrashRefusalRequest, TrashRefusalResponse, TrashReleaseResponse
from lakehouse.records.table_rows import TableRow
from lakehouse.records.trash import TrashKind, TrashRecord


async def require_can_reclaim_trash(context: AuthzContextDep) -> None:
    """Refuse a caller without `can_reclaim_trash` on the estate root."""
    await door_gates.require_relation(context, relation="can_reclaim_trash", obj=context.settings.fga_root_object)


management_router = APIRouter(prefix="/management/v1/trash", tags=["trash-reclaim"], dependencies=[Depends(require_can_reclaim_trash)])


@management_router.post("/{kind}/{uuid}/release")
async def release_trash(
    *,
    kind: TrashKind,
    uuid: str,
    resolver: ResolverDep,
    context: AuthzContextDep,
    announcer: AnnouncerDep,
    database: DatabaseDep,
) -> TrashReleaseResponse:
    """Release a dropped table or namespace whose undrop deadline has passed: every grant on it is revoked, for good.

    Requires `can_reclaim_trash`. Each person who loses a grant is named in an event. The bytes stay until the trash entry
    is reclaimed.

    Refused with 409 (code 19) before the deadline, while another request is still acting on the object or its events are
    not sent yet, and when a live object holds its name or location again. An undrop racing this at the deadline is
    decided for exactly one of them. A uuid with no trash entry is answered 404. After a failure the release can be sent
    again.
    """
    try:
        removed, stamped = await _release(kind, uuid, resolver=resolver, context=context, announcer=announcer, database=database)
    except Exception as failed:
        _audited(AuditAction.TRASH_RELEASE, AuditOutcome.FAILURE, context.token, kind=kind, uuid=uuid, reason=f"{type(failed).__name__}: {failed}"[:300])
        raise
    _audited(AuditAction.TRASH_RELEASE, AuditOutcome.SUCCESS, context.token, kind=kind, uuid=uuid, tuples_revoked=removed, stamped=stamped)
    return TrashReleaseResponse(tuples_revoked=removed, stamped=stamped)


async def _release(kind: TrashKind, uuid: str, *, resolver: Resolver, context: AuthzContext, announcer: Announcer, database: Database) -> tuple[int, bool]:
    """Release a trashed object, answering how many grants went and whether its row is marked released.

    Raises:
        TableNotFoundError: No trashed table holds that uuid.
        NamespaceNotFoundError: No trashed namespace holds that uuid.
        InvalidTableStateError: The release is refused; the refusal is counted on the row unless it waits for the relay.
    """
    async with database.reading() as session:
        record = await trash_reclaim.read_record(session, kind, uuid)
    # Only a wait for the relay, so it is not counted as a refusal of the record.
    if (waiting := await _unannounced_refusal(announcer, kind=kind, uuid=uuid)) is not None:
        raise InvalidTableStateError(waiting)
    async with database.reading() as session:
        holder = await trash_reclaim.place_holder(session, record)
    if (reason := trash_reclaim.release_refusal(record) or await _standing_refusal(resolver, record, holder, kind=kind, uuid=uuid)) is not None:
        raise await _noted(database, kind=kind, uuid=uuid, reason=reason)
    # Released already: its grants are revoked again, which takes what a failed release left.
    if record.is_released:
        return await _revoke_and_tell(record, uuid=uuid, kind=kind, context=context, announcer=announcer), True
    release = uuid4().hex
    async with database.writing() as session:
        claimed = await trashing.claim_release(session, uuid, kind=kind, by=release)
    if claimed is None:
        raise await _noted(database, kind=kind, uuid=uuid, reason="the record changed while its release was judged: an undrop or another release holds it")
    try:
        removed = await _revoke_and_tell(record, uuid=uuid, kind=kind, context=context, announcer=announcer)
    except Exception:
        # Some grants may be gone already, so the claim is given up for the next release to finish. If that fails too, the
        # catalog withdraws the claim when its lease ends.
        async with database.writing() as session:
            await trashing.withdraw_step(session, [uuid], step="release", by=release)
        raise
    async with database.writing() as session:
        return removed, await trashing.confirm_release(session, uuid, by=release)


async def _revoke_and_tell(record: TrashRecord, *, uuid: str, kind: TrashKind, context: AuthzContext, announcer: Announcer) -> int:
    """Revoke every grant on the released object and announce each person's loss, answering how many grants went.

    The announcements are filed before the revoke, so a release that fails after it still sends them.
    """
    obj = fga_ids.object_of(kind, uuid)
    held = await fga_reads.read_object_tuples(wired, obj) if (wired := decisions.wired(context.settings, context.client)) is not None else []
    told = {(t.object, t.relation, t.user): _revoked(t, record, uuid=uuid, actor=actor_of(context.token)) for t in held if fga_ids.names_someone(str(t.user))}
    async with announcer.announcing(door="trash_release", target=obj, announcements=list(told.values())) as filing:
        removed = await object_grants.revoke_expired_object(context, obj)
        await _tell_who_lost_a_grant(filing, removed, told, record=record, uuid=uuid, token=context.token)
    return len(removed)


async def _tell_who_lost_a_grant(
    filing: Filing,
    removed: list[fga_writes.ClientTuple],
    told: dict[tuple[str, str, str], Announcement],
    *,
    record: TrashRecord,
    uuid: str,
    token: Caller | None,
) -> None:
    """Send the `grant_revoked` filed for each person among the removed tuples; a tuple between two objects names nobody."""
    for t in removed:
        if fga_ids.names_someone(str(t.user)):
            await filing.send(told.get((t.object, t.relation, t.user)) or _revoked(t, record, uuid=uuid, actor=actor_of(token)))


@management_router.post("/{kind}/{uuid}/credentials", response_model_exclude_none=True)
async def vend_reclaim_credentials(
    *,
    kind: TrashKind,
    uuid: str,
    resolver: ResolverDep,
    settings: SettingsDep,
    token: CurrentToken,
    subject: CurrentSubject,
    vendor: VendorDep,
    database: DatabaseDep,
) -> CredentialResponse:
    """Issue a credential that can delete the bytes of one trashed table, at its location and in its data directories only.

    Requires `can_reclaim_trash`. Refused with 409 (code 19) before the entry is released, for a location that is not
    the trashed table's own, and while a live table or a registered clone still uses the bytes. A uuid with no trash
    entry is answered 404. Once the bytes are gone, end the entry with `DELETE /management/v1/trash/{kind}/{uuid}`.
    """
    async with database.reading() as session:
        record = await trash_reclaim.read_record(session, kind, uuid)
        holder = await trash_reclaim.place_holder(session, record)
    if (
        reason := trash_reclaim.vend_refusal(record, holder, kind=kind, uuid=uuid)
        or await _standing_refusal(resolver, record, holder, kind=kind, uuid=uuid)
        or await run_in_threadpool(trash_reclaim.clone_refusal, settings, record)
    ) is not None:
        raise await _noted(database, kind=kind, uuid=uuid, reason=reason)
    scope = await run_in_threadpool(partial(trash_reclaim.scope_of, database, record, uuid=uuid))
    vended = await run_in_threadpool(partial(reclaim_or_refuse, vendor, scope, session_name=role_session_name(subject)))
    if vended is None:
        return CredentialResponse(mode="server_mediated")
    audit(
        AuditAction.VEND_CREDENTIALS,
        AuditOutcome.SUCCESS,
        subject=caller_subject(token),
        resource=fga_ids.object_of(kind, uuid),
        tier="reclaim",
        door="trash_credentials",
    )
    creds = VendedCredentials(storage_options=vended.as_storage_options().in_clear(), expires_at_millis=vended.expires_at_millis)
    return CredentialResponse(mode="direct", credentials=creds, location=scope.location)


@management_router.delete("/{kind}/{uuid}")
async def end_trash(
    *, kind: TrashKind, uuid: str, resolver: ResolverDep, context: AuthzContextDep, database: DatabaseDep, body: TrashEndRequest
) -> TrashEndResponse:
    """Remove a trash entry whose bytes are gone, with every grant and record still kept for the object.

    `event` is the signed event that tells the object is purged. The catalog publishes it once the entry is removed, and
    refuses with 400 a request without one and an event that names another object or another action.

    Requires `can_reclaim_trash`. Refused with 409 (code 19) while the object's location or one of its data directories
    still holds a file, before the entry is released, for a location that is not the trashed table's own, and when a
    live object holds its name or location again. A uuid with no trash entry is answered 404.
    """
    try:
        announced = _purge_of(body.event, kind=kind, uuid=uuid)
        async with database.reading() as session:
            record = await trash_reclaim.read_record(session, kind, uuid)
            holder = await trash_reclaim.place_holder(session, record)
        judged = partial(trash_reclaim.end_refusal, context.settings, database, record, holder=holder, kind=kind, uuid=uuid)
        if (reason := await run_in_threadpool(judged) or await _standing_refusal(resolver, record, holder, kind=kind, uuid=uuid)) is not None:
            raise await _noted(database, kind=kind, uuid=uuid, reason=reason)
        revoked = await object_grants.revoke_removed_object(context, fga_ids.object_of(kind, uuid))
        # With control events off no stream takes one, so the event would stay owed for good.
        owed = announced if context.settings.control_emit_enabled else None
        await object_endings.end_trashed(context.settings, database, record, kind=kind, uuid=uuid, announced=owed)
    except Exception as failed:
        _audited(AuditAction.TRASH_END, AuditOutcome.FAILURE, context.token, kind=kind, uuid=uuid, reason=f"{type(failed).__name__}: {failed}"[:300])
        raise
    _audited(AuditAction.TRASH_END, AuditOutcome.SUCCESS, context.token, kind=kind, uuid=uuid, tuples_revoked=revoked)
    return TrashEndResponse(tuples_revoked=revoked)


def _purge_of(event: dict[str, Any], *, kind: TrashKind, uuid: str) -> CloudEvent:
    """The envelope of ``event``, the purge of the ``kind`` object ``uuid`` names. Its signature is the relay's to verify.

    Raises:
        InvalidInputError: It is no control event, or tells anything but that object's purge.
    """
    obj = fga_ids.object_of(kind, uuid)
    try:
        told = CatalogControlEvent.model_validate(event)
        envelope = control_envelope(event)
    except ValidationError as exc:
        raise InvalidInputError(f"the event is no control event: {exc.error_count()} of its fields are refused") from exc
    if (told.action, told.object_id) != (f"{kind}_purged", obj):
        raise InvalidInputError(f"the event tells {told.action} of {told.object_id!r}; the end of this record announces the purge of {obj!r}")
    return envelope


@management_router.post("/{kind}/{uuid}/refusals")
async def note_trash_refusal(*, kind: TrashKind, uuid: str, body: TrashRefusalRequest, database: DatabaseDep) -> TrashRefusalResponse:
    """Count a failed attempt to reclaim a trash entry, with its reason, and answer the number of attempts.

    Requires `can_reclaim_trash`. Entries refused often are taken up after the others; the count decides nothing else. A
    uuid with no trash entry is answered 404.
    """
    async with database.writing() as session:
        await trash_reclaim.read_record(session, kind, uuid)
        attempts = await trashing.note_refusal(session, uuid, kind=kind, reason=body.reason)
    return TrashRefusalResponse(attempts=attempts)


def _audited(action: AuditAction, outcome: AuditOutcome, token: Caller | None, *, kind: TrashKind, uuid: str, **fields: object) -> None:
    """Audit an act on a trashed object, in the name of the caller that asked for it."""
    audit(action, outcome, subject=caller_subject(token), resource=fga_ids.object_of(kind, uuid), **fields)


async def _noted(database: Database, *, kind: TrashKind, uuid: str, reason: str) -> InvalidTableStateError:
    """Count the refusal on the object's row and return the error to raise."""
    async with database.writing() as session:
        await trashing.note_refusal(session, uuid, kind=kind, reason=reason)
    return InvalidTableStateError(reason)


async def _unannounced_refusal(announcer: Announcer, *, kind: TrashKind, uuid: str) -> str | None:
    """Why the record must wait for unsent announcements on the object, or `None`.

    The relay announces a drop that stopped part-way, and reads the drop's record to tell that it landed. Were the record
    released and purged first, nobody would announce the drop. The wait ends with the filing's lease and one relay tick.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer.
    """
    if await announcer.filed_on(fga_ids.object_of(kind, uuid)):
        return "a door's announcements on the object are not sent yet; the relay sends them before its grants go"
    return None


async def _standing_refusal(resolver: Resolver, record: TrashRecord, holder: TableRow | None, *, kind: TrashKind, uuid: str) -> str | None:
    """Why the trashed object is live again, or `None`.

    An undrop that crashed leaves its record beside the object it restored. A table is live when the name on its row
    resolves to its location. An object without a location is live when its name resolves to the record's uuid.
    """
    if holder is not None:
        return await _place_held(resolver, holder)
    segments = parse_identifier(record.id)
    if not segments:
        return None
    try:
        standing = await resolver.namespace_uuid(segments) if kind == "namespace" else (await resolver.table(segments)).uuid
    except TableNotFoundError, NamespaceNotFoundError:
        return None
    if standing != uuid:
        return None
    return f"the live {kind} {fga_ids.canonical_object_id(segments)!r} holds the record's uuid again, so the record is not the trash's"


async def _place_held(resolver: Resolver, holder: TableRow) -> str | None:
    """The refusal when the name on the row resolves to the row's own location, else `None`."""
    try:
        resolved = await resolver.table(holder.segments)
    except TableNotFoundError, NamespaceNotFoundError:
        return None
    if resolved.location is None or decoded_path(resolved.location) != holder.path:
        return None
    return f"the live table {holder.name!r} holds the record's place, so its bytes are not the trash's"


def _revoked(t: fga_writes.ClientTuple, record: TrashRecord, *, uuid: str, actor: str | None) -> Announcement:
    """The `grant_revoked` announcement of one tuple a release removes."""
    namespace_uuid = record.namespace_uuid
    return announcing.grant_announcement(
        t,
        action="grant_revoked",
        actor=actor,
        object_name=record.id,
        object_uuid=uuid,
        namespace_uuid=namespace_uuid if isinstance(namespace_uuid, str) else None,
        extra={"reason": "trash_expired"},
    )
