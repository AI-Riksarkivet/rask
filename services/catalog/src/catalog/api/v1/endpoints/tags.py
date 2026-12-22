"""The table tag endpoints."""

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
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from catalog.services.table_claims import DoorTable
from catalog.services.tables import refs, versions
from lakehouse.events.control_events import CatalogControlEvent, ControlAction
from lakehouse.governed import fga_ids
from lakehouse.lancekit.branch_layout import HIDDEN_BRANCH_TAG_PREFIX
from lakehouse.records import clone_sources


spec_router = APIRouter(prefix="/v1/table", tags=["tag"])


def _refuse_a_catalog_tag(tag: str) -> None:
    """Refuse a tag the catalog writes itself, which keeps a version a clone or a deleted branch still reads.

    Raises:
        InvalidInputError: `tag` is under `rask.clone.` or `rask.trash.`.
    """
    if tag.startswith(clone_sources.TAG_PREFIX):
        raise InvalidInputError(
            f"tag {tag!r} is the catalog's own: a tag under {clone_sources.TAG_PREFIX!r} keeps the version a registered clone reads, "
            "and is released when that clone ends"
        )
    if tag.startswith(HIDDEN_BRANCH_TAG_PREFIX):
        raise InvalidInputError(
            f"tag {tag!r} is the catalog's own: a tag under {HIDDEN_BRANCH_TAG_PREFIX!r} keeps the version a deleted branch was cut "
            "from while that branch can still be restored"
        )


@spec_router.post("/{id}/tags/list", response_model_exclude_none=True)
def list_table_tags(*, id: str, table: DoorTableDep, so: StorageOptionsDep, limit: ListLimit, page_token: str | None = None) -> ListTableTagsResponse:
    """List the table's tags, a page at a time."""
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
    """Tag a table version with a name you choose, and announce it as a `table_tag_created` event.

    A tagged version is kept when old versions are cleaned up. A name under `rask.clone.` or `rask.trash.` is the
    catalog's own and is refused with 400.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    # The tag's version is no part of the evidence: another request may move the tag before the relay reads it.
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
    """The table version a tag points to."""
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
    """Move an existing tag to another table version, and announce it as a `table_tag_updated` event.

    The event carries the new version. A tag that already names the version is left as it is, and nothing is announced. A
    name under `rask.clone.` or `rask.trash.` is the catalog's own and is refused with 400.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    standing = await run_in_threadpool(refs.listed_tag, table, so, body.tag)
    if standing is not None and (recorded_branch(standing.get("branch")), standing.get("version")) == (recorded_branch(body.branch), body.version):
        return UpdateTableTagResponse()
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
    """Delete a tag from the table, and announce it as a `table_tag_deleted` event.

    Requires `can_drop` on the table, because a cleanup may then remove the version the tag kept. The table's deletion
    protection does not prevent it. A name under `rask.clone.` or `rask.trash.` is the catalog's own and is refused with
    400.
    """
    segments = parse_identifier(id)
    body.id = reconcile_body_id(segments, body.id)
    _refuse_a_catalog_tag(body.tag)
    # Read while the tag exists, since nothing records it after. The incarnation tells this tag from one another request
    # creates under the same name.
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
    """A tag's control event, to be filed before the change so that the relay can send it if the request stops after it."""
    event = CatalogControlEvent(
        action=action,
        object_type="table",
        object_id=fga_ids.table_object(table.resolved.require_uuid()),
        object_name=fga_ids.canonical_object_id(segments),
        actor=actor_of(token),
        extra=extra,
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))
