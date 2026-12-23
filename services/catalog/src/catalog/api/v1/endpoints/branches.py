"""The endpoints that list, create, delete and restore a table's branches.

They run on the Lance dataset itself, because the namespace backend refuses every branch operation.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    ConcurrentModificationError,
    CreateTableBranchRequest,
    CreateTableBranchResponse,
    DeleteTableBranchRequest,
    DeleteTableBranchResponse,
    InvalidTableStateError,
    ListTableBranchesRequest,
    ListTableBranchesResponse,
)
from pydantic import BaseModel, ConfigDict

from catalog.api.announcing import AnnouncerDep
from catalog.api.authz import door_gates
from catalog.api.authz.context import AuthzContextDep
from catalog.api.authz.rungs import SKIP_RECOVERY_WINDOW_RELATION
from catalog.api.dependencies import ClockDep, ControlEmitterDep, DatabaseDep, DoorTableDep, SettingsDep, StorageOptionsDep
from catalog.api.pagination import ListLimit
from catalog.api.rask_params import RaskFlag
from catalog.api.security import Caller, CurrentToken, actor_of, record_actor_of
from catalog.core.config import Settings
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.services import erasure_release, trash_doors
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from catalog.services.owed_control import CatalogControl
from catalog.services.table_claims import DoorTable
from catalog.services.tables import hidden_branches, refs, versions
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent, ControlAction
from lakehouse.governed import fga_ids
from lakehouse.process.supervision import is_fault
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)

spec_router = APIRouter(prefix="/v1/table", tags=["branch"])
management_router = APIRouter(prefix="/management/v1/table", tags=["branch"])


@spec_router.post("/{id}/branches/list", response_model_exclude_none=True)
def list_table_branches(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    limit: ListLimit,
    page_token: str | None = None,
) -> ListTableBranchesResponse:
    """List the table's branches, a page at a time. Main and deleted branches are not listed."""
    req = ListTableBranchesRequest(id=parse_identifier(id), page_token=page_token, limit=limit)
    return refs.list_branches(table, so, req)


@spec_router.post("/{id}/branches/create", response_model_exclude_none=True)
async def create_table_branch(
    *,
    id: str,
    body: CreateTableBranchRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    announcer: AnnouncerDep,
    token: CurrentToken = None,
) -> CreateTableBranchResponse:
    """Create a branch from main, or from the branch and version the body names.

    Announced as a `table_branch_created` event.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    # Filed before the change (ADR 0205). The parent is known only afterwards and is added when the event is sent.
    written = RefAt(location=table.location, ref="branch", name=body.name, since=datetime.now(UTC))
    created = _branch_event(table, written, segments=segments, token=token, action="table_branch_created", extra={"branch": body.name})
    async with announcer.announcing(door="create_table_branch", target=fga_ids.table_object(table.resolved.require_uuid()), announcements=[created]) as filing:
        async with filing.changing():
            response = await run_in_threadpool(refs.create_branch, table, so, body)
        recorded = await run_in_threadpool(_recorded_parent, table, so, body)
        await filing.send(_with_extra(created, {"branch": body.name, **recorded}))
    return response


def _recorded_parent(table: DoorTable, so: StorageOptions, body: CreateTableBranchRequest) -> dict[str, Any]:
    """The parent the dataset recorded for a branch just created, empty when it cannot be read.

    The request is no substitute: for a branch cut from main's latest version it names no parent at all.
    """
    try:
        listed = refs.list_branches(table, so, ListTableBranchesRequest(id=body.id))
        entry = (listed.branches or {}).get(body.name)
    except BaseException as exc:
        # The branch exists already, so it is announced without its parent, even after a panic in Lance.
        if not is_fault(exc):
            raise
        log.warning("branch_parent_unreadable", extra={"branch": body.name, "error": str(exc)[:300], "error_type": type(exc).__name__})
        return {}
    if entry is None:
        return {}
    recorded: dict[str, Any] = {"parent_branch": entry.parent_branch, "parent_version": entry.parent_version}
    # A branch deleted and made again under the same name restarts its version numbers; this id tells the two apart.
    if (identifier := (entry.metadata or {}).get(versions.BRANCH_IDENTIFIER_KEY)) is not None:
        recorded[versions.BRANCH_IDENTIFIER_KEY] = identifier
    return recorded


@spec_router.post("/{id}/branches/delete", response_model_exclude_none=True)
async def delete_table_branch(
    *,
    id: str,
    body: DeleteTableBranchRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    control: ControlEmitterDep,
    announcer: AnnouncerDep,
    settings: SettingsDep,
    database: DatabaseDep,
    clock: ClockDep,
    context: AuthzContextDep,
    token: CurrentToken = None,
    purge: RaskFlag = False,
) -> DeleteTableBranchResponse:
    """Delete a branch, with the branches nested inside it.

    Requires `can_drop`; the table's deletion protection does not prevent it. When the table's warehouse keeps deleted
    objects for a time, the branch can be brought back until then with `POST
    /management/v1/table/{id}/branches/restore`. Otherwise, or while an erasure of the table is open, it is gone at
    once, and the files only it held can be cleaned up.

    `purge=true` deletes for good at once. Where the warehouse would have kept the branch, that also requires
    `can_skip_recovery_window`.

    Each branch removed is announced as a `table_branch_deleted` event, also when the delete stops part-way. Refused
    with 409 (code 19) while a tag names a version on the branch or another branch was created from it: delete that
    first. Refused with 409 (code 14) when the branches change or an erasure of the table starts meanwhile: retry it.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    if purge and await _grace_days(settings, database, segments) > 0:
        await door_gates.require_relation(
            context,
            relation=SKIP_RECOVERY_WINDOW_RELATION,
            obj=fga_ids.table_object(table.resolved.require_uuid()),
            label=fga_ids.canonical_object_id(segments),
        )
    hiding = None if purge else await _hiding(settings, database, control, table=table, segments=segments, token=token, now=clock())
    # A delete for good files an announcement for each branch first (ADR 0205), and is refused when the branches it would
    # remove are no longer those. A recoverable delete files none here: each branch is announced in the transaction that
    # hides it.
    doomed = await run_in_threadpool(refs.branches_a_delete_removes, table, so, body.name) if hiding is None else {}
    removing = {
        name: _branch_event(
            table,
            RefAt(location=table.location, ref="branch", name=name, gone=True, identifier=identifier),
            segments=segments,
            token=token,
            action="table_branch_deleted",
            extra={"branch": name, **({versions.BRANCH_IDENTIFIER_KEY: identifier} if identifier is not None else {})},
        )
        for name, identifier in doomed.items()
    }
    target = fga_ids.table_object(table.resolved.require_uuid())
    async with announcer.announcing(door="delete_table_branch", target=target, announcements=list(removing.values())) as filing, filing.changing():
        try:
            removed = await run_in_threadpool(partial(refs.delete_branch, table, so, body, hiding=hiding, expected=doomed if hiding is None else None))
        except (refs.BranchDeleteStoppedError, refs.BranchHideStoppedError, refs.BranchHideRefusedError) as stopped:
            for branch in (each for each in stopped.removed if not each.announced):
                await filing.send(removing[branch.name])
            raise
        for branch in (each for each in removed if not each.announced):
            await filing.send(removing[branch.name])
    return DeleteTableBranchResponse()


async def _telling(control: CatalogControl, segments: list[str], *, table_uuid: str, token: Caller | None) -> hidden_branches.Telling:
    """How this request announces each branch it hides or brings back."""
    return await hidden_branches.telling(control, table_uuid=table_uuid, table_name=fga_ids.canonical_object_id(segments), actor=actor_of(token))


async def _grace_days(settings: Settings, database: Database, segments: list[str]) -> float:
    """The days a deleted branch of the table is kept; 0 when `LANCE_BRANCH_TRASH_ENABLED` is off or its warehouse keeps nothing."""
    return await trash_doors.drop_grace_days(database, settings, segments) if settings.branch_trash_enabled else 0


async def _hiding(
    settings: Settings, database: Database, control: CatalogControl, *, table: DoorTable, segments: list[str], token: Caller | None, now: datetime
) -> Callable[[], hidden_branches.Hiding | None] | None:
    """The decision to hide a deleted branch, or `None` when the delete is for good.

    It is for good when no deleted branch is kept (`_grace_days`), the table has no uuid, or an erasure of the table is
    open, since an erasure cannot see a hidden branch.

    The answer is called again once the delete holds the table's history, and refuses the delete if an erasure has begun:
    no announcement was filed, so it may not delete for good instead.
    """
    table_uuid = table.resolved.uuid
    if table_uuid is None or await run_in_threadpool(erasure_release.erasure_in_flight, database, table_uuid):
        return None
    days = await _grace_days(settings, database, segments)
    if days <= 0:
        return None
    telling = await _telling(control, segments, table_uuid=table_uuid, token=token)
    by = record_actor_of(token)

    def decide() -> hidden_branches.Hiding | None:
        if erasure_release.erasure_in_flight(database, table_uuid):
            raise ConcurrentModificationError("an erasure of the table began while its branch was being deleted; nothing was deleted, retry")
        return hidden_branches.Hiding(dropped_by=by, dropped_at=now, expires_at=now + timedelta(days=days), telling=telling)

    return decide


def _branch_event(
    table: DoorTable, evidence: RefAt, *, segments: list[str], token: Caller | None, action: ControlAction, extra: dict[str, Any]
) -> Announcement:
    """A branch's announcement, filed before the change and counted as true once the evidence holds."""
    event = CatalogControlEvent(
        action=action,
        object_type="table",
        object_id=fga_ids.table_object(table.resolved.require_uuid()),
        object_name=fga_ids.canonical_object_id(segments),
        actor=actor_of(token),
        extra=extra,
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))


def _with_extra(announcement: Announcement, extra: dict[str, Any]) -> Announcement:
    """The announcement with its event's `extra` replaced, under the id it was filed with."""
    message = announcement.message
    if not isinstance(message, ControlMessage):
        return announcement
    return announcement.model_copy(update={"message": ControlMessage(event=message.event.model_copy(update={"extra": extra}))})


class RestoreTableBranchRequest(BaseModel):
    """Which deleted branch to bring back."""

    model_config = ConfigDict(extra="forbid")

    name: str


class RestoreTableBranchResponse(BaseModel):
    """The branches brought back: the one named, and the deleted branches nested inside it."""

    restored: list[str]


@management_router.post("/{id}/branches/restore")
async def restore_table_branch(
    *,
    id: str,
    body: RestoreTableBranchRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    control: ControlEmitterDep,
    database: DatabaseDep,
    clock: ClockDep,
    token: CurrentToken = None,
) -> RestoreTableBranchResponse:
    """Bring back a deleted branch, with every commit made on it.

    Requires `can_drop`. Answered 404 (code 22) when no deleted branch of that name is kept. Refused with 409 once its
    deadline has passed, while an erasure of the table is open, and while its delete is still being finished. Each branch
    brought back is announced as a `table_branch_created` event. If the store or the database fails part-way the answer
    is 503, and the catalog finishes the restore itself.
    """
    segments = parse_identifier(id)
    async with database.reading() as session:
        erasing = await erasure_release.in_flight(session, table.resolved.require_uuid())
    if erasing:
        # The branch's files may hold the rows being erased.
        raise InvalidTableStateError("an erasure of this table is in flight: no deleted branch of it is restored")
    telling = await _telling(control, segments, table_uuid=table.resolved.require_uuid(), token=token)
    restored = await run_in_threadpool(partial(refs.restore_branch, table, so, body.name, now=clock(), telling=telling))
    return RestoreTableBranchResponse(restored=[branch.name for branch in restored])


class DeletedTableBranch(BaseModel):
    """A deleted branch that can still be restored."""

    name: str
    #: The branch it was cut from, `None` for main, and the version of that branch.
    parent_branch: str | None
    parent_version: int
    deleted_at: datetime
    #: When it is deleted for good.
    expires_at: datetime


class ListDeletedTableBranchesResponse(BaseModel):
    """The table's deleted branches that can still be restored, by name."""

    branches: list[DeletedTableBranch]
    #: For how many days a branch deleted now is kept, 0 when it is deleted for good.
    grace_days: float


@management_router.post("/{id}/branches/deleted/list")
async def list_deleted_table_branches(
    *, id: str, table: DoorTableDep, settings: SettingsDep, database: DatabaseDep, clock: ClockDep
) -> ListDeletedTableBranchesResponse:
    """List the deleted branches of the table that can still be restored, each with the time it is deleted for good.

    `grace_days` is for how many days a branch deleted now can be restored, 0 when it is deleted for good. While an
    erasure of the table is open, a deleted branch is gone at once whatever `grace_days` says.

    Requires `can_get_metadata`.
    """
    grace_days = await _grace_days(settings, database, parse_identifier(id))
    if table.resolved.uuid is None:
        return ListDeletedTableBranchesResponse(branches=[], grace_days=grace_days)
    kept = await run_in_threadpool(partial(refs.deleted_branches, table, now=clock()))
    return ListDeletedTableBranchesResponse(
        grace_days=grace_days,
        branches=[
            DeletedTableBranch(
                name=hidden.name,
                parent_branch=hidden.parent_branch,
                parent_version=hidden.parent_version,
                deleted_at=hidden.dropped_at,
                expires_at=hidden.deadline,
            )
            for hidden in kept
        ],
    )
