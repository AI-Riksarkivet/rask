"""Tag endpoints (implemented via the pylance data plane)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from lance_namespace import (
    CreateTableTagRequest,
    CreateTableTagResponse,
    DeleteTableTagRequest,
    DeleteTableTagResponse,
    GetTableTagVersionRequest,
    GetTableTagVersionResponse,
    InvalidInputError,
    ListTableTagsRequest,
    ListTableTagsResponse,
    UpdateTableTagRequest,
    UpdateTableTagResponse,
)

from catalog.api.announcing import AnnouncerDep
from catalog.api.dependencies import DoorTableDep, StorageOptionsDep
from catalog.api.pagination import ListLimit
from catalog.api.security import Caller, CurrentToken, actor_of
from catalog.core.identifiers import parse_identifier, reconcile_body_id
from catalog.core.version_retention import recorded_branch
from catalog.services import hidden_branch_rows
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from catalog.services.table_claims import DoorTable
from catalog.services.tables import refs, versions
from lakehouse.events.control_events import CatalogControlEvent, ControlAction
from lakehouse.governed import fga_ids
from lakehouse.records import clone_sources


spec_router = APIRouter(prefix="/v1/table", tags=["tag"])


def _refuse_a_catalog_tag(tag: str) -> None:
    """Refuse a tag the catalog writes itself, on every door that writes a tag: the tag a registered clone holds on the
    source version it reads (`lakehouse.records.clone_sources`), which the clone's own end releases. Every other name is the
    caller's, `published` and `stable` included: marking a version ready is a pipeline's own tag (ADR 0212).

    Raises:
        InvalidInputError: ``tag`` is under `rask.clone.` or `rask.trash.`.
    """
    if tag.startswith(clone_sources.TAG_PREFIX):
        raise InvalidInputError(
            f"tag {tag!r} is the catalog's own: a tag under {clone_sources.TAG_PREFIX!r} keeps the version a registered clone reads, "
            "and is released when that clone ends"
        )
    if tag.startswith(hidden_branch_rows.TAG_PREFIX):
        raise InvalidInputError(
            f"tag {tag!r} is the catalog's own: a tag under {hidden_branch_rows.TAG_PREFIX!r} keeps the version a deleted branch was cut "
            "from while that branch can still be restored"
        )


@spec_router.post("/{id}/tags/list", response_model_exclude_none=True)
def list_table_tags(*, id: str, table: DoorTableDep, so: StorageOptionsDep, limit: ListLimit, page_token: str | None = None) -> ListTableTagsResponse:
    """List the table's tags, a page at a time — wraps lance_namespace ListTableTags."""
    req = ListTableTagsRequest(id=parse_identifier(id), page_token=page_token, limit=limit)
    return refs.list_tags(table, so, req)


@spec_router.post("/{id}/tags/create", response_model_exclude_none=True)
async def create_table_tag(
    *,
    id: str,
    body: CreateTableTagRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    announcer: AnnouncerDep,
    token: CurrentToken = None,
) -> CreateTableTagResponse:
    """Tag the given table version with a name — wraps lance_namespace CreateTableTag.

    ANNOUNCED ON THE CONTROL LANE ([[LH-056]]) and UNTARGETED, by the rule the estate codified: a
    control event is targeted when it changes what a specific PERSON may do or must do, not when it
    changes an object. A tag is a ref, so this joins the members that name nobody.

    A TAG IS HOW A PIPELINE MARKS A VERSION READY (`lance_docs/lance/guide/tags_and_branches.md`), under a name it
    chooses, so each of the three ref mutations is announced: a reader holding "tag -> version" learns it moved.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    # Landed once a tag of the name was created since the filing, whatever version a later move gave it.
    written = RefAt(location=table.location, ref="tag", name=body.tag, since=datetime.now(UTC))
    extra = {"tag": body.tag, "version": body.version, **await run_in_threadpool(versions.tag_event_ref, table.location, so, segments, branch=body.branch)}
    created = _tag_event(table, written, segments=segments, token=token, action="table_tag_created", extra=extra)
    async with announcer.announcing(door="create_table_tag", target=fga_ids.table_object(table.resolved.require_uuid()), announcements=[created]) as filing:
        async with filing.changing():
            response = await run_in_threadpool(refs.create_tag, table, so, body)
        await filing.send(created)
    return response


@spec_router.post("/{id}/tags/version", response_model_exclude_none=True)
def get_table_tag_version(*, id: str, body: GetTableTagVersionRequest, table: DoorTableDep, so: StorageOptionsDep) -> GetTableTagVersionResponse:
    """Resolve which table version a tag points to — wraps lance_namespace GetTableTagVersion."""
    body.id = reconcile_body_id(parse_identifier(id), body.id)
    return refs.get_tag_version(table, so, body)


@spec_router.post("/{id}/tags/update", response_model_exclude_none=True)
async def update_table_tag(
    *,
    id: str,
    body: UpdateTableTagRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    announcer: AnnouncerDep,
    token: CurrentToken = None,
) -> UpdateTableTagResponse:
    """Move an existing tag to a new table version — wraps lance_namespace UpdateTableTag.

    A MOVE IS NOT A CREATE. The name survives and the version under it changes, so a consumer holding
    "tag -> version" has stale state with no failing read to discover it by; `version` rides in `extra`
    so it can be corrected without a re-read.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    moved = RefAt(location=table.location, ref="tag", name=body.tag, since=datetime.now(UTC), branch=recorded_branch(body.branch), version=body.version)
    extra = {"tag": body.tag, "version": body.version, **await run_in_threadpool(versions.tag_event_ref, table.location, so, segments, branch=body.branch)}
    updated = _tag_event(table, moved, segments=segments, token=token, action="table_tag_updated", extra=extra)
    async with announcer.announcing(door="update_table_tag", target=fga_ids.table_object(table.resolved.require_uuid()), announcements=[updated]) as filing:
        async with filing.changing():
            response = await run_in_threadpool(refs.update_tag, table, so, body)
        await filing.send(updated)
    return response


@spec_router.post("/{id}/tags/delete", response_model_exclude_none=True)
async def delete_table_tag(
    *,
    id: str,
    body: DeleteTableTagRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    announcer: AnnouncerDep,
    token: CurrentToken = None,
) -> DeleteTableTagResponse:
    """Delete a tag from the table — wraps lance_namespace DeleteTableTag.

    Authorization alone governs it (``can_drop``): a tag pins the version it names against cleanup, so deleting
    one makes that version reclaimable, which is history reclaim, and deletion protection guards dropping the
    table, not its history (ADR 0150). The catalog's own clone tags are refused here.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    # The ref the tag pinned and the incarnation it is, read while the tag still exists: after the delete nothing records
    # either, and the incarnation keeps the delete landed once another request creates the name again.
    standing = await run_in_threadpool(refs.listed_tag, table, so, body.tag)
    pinned_ref = await run_in_threadpool(
        versions.tag_event_ref, table.location, so, segments, branch=recorded_branch(standing.get("branch")) if standing else None
    )
    gone = RefAt(location=table.location, ref="tag", name=body.tag, gone=True, identifier=versions.tag_incarnation(standing))
    deleted = _tag_event(table, gone, segments=segments, token=token, action="table_tag_deleted", extra={"tag": body.tag, **pinned_ref})
    async with announcer.announcing(door="delete_table_tag", target=fga_ids.table_object(table.resolved.require_uuid()), announcements=[deleted]) as filing:
        async with filing.changing():
            response = await run_in_threadpool(refs.delete_tag, table, so, body)
        await filing.send(deleted)
    return response


def _tag_event(table: DoorTable, evidence: RefAt, *, segments: list[str], token: Caller | None, action: ControlAction, extra: dict[str, Any]) -> Announcement:
    """A tag's control event as its door files it, before the change: untargeted, naming the table and the tag.

    FILED BEFORE THE CHANGE (ADR 0205) on evidence the relay reads from the table's own refs (``RefAt``), so a door
    that stops once its tag is written is announced by the relay, and one refused before it changed anything withdraws
    its filing (``Filing.changing``).
    """
    event = CatalogControlEvent(
        action=action,
        object_type="table",
        object_id=fga_ids.table_object(table.resolved.require_uuid()),
        object_name=fga_ids.canonical_object_id(segments),
        actor=actor_of(token),
        extra=extra,
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))
