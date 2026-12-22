"""The maintenance endpoints: reclaim a table's old versions, disarm its automatic cleanup, and list the tables due.

A branch keeps its own files under `tree/{branch}/` (`lance_docs/lance/format/table/branch_tag.md`), so reclaiming
through a branch deletes none of the parent's.
"""

import logging
from collections.abc import Sequence
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool

from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, DoorTableDep, SettingsDep, StorageOptionsDep
from catalog.schemas import DueTable, GcPreview, GcRequest, GcRunResult, MaintenanceDueResponse
from catalog.services import maintenance, maintenance_commits, table_claims
from lakehouse.governed import fga_ids
from lakehouse.lancekit import branch_layout
from lakehouse.maintenance_doors import CleanupDisarmed
from lakehouse.records import maintenance_due
from lakehouse.records.history_holds import HistoryWork
from lakehouse.storage import stored_objects
from lakehouse.table_paths import store_place


log = logging.getLogger(__name__)

table_router = APIRouter(prefix="/management/v1/table", tags=["maintenance"])
due_router = APIRouter(prefix="/management/v1/maintenance", tags=["maintenance"])


@table_router.post("/{id}/maintenance/preview")
async def preview_maintenance(
    *,
    id: str,  # noqa: ARG001
    body: GcRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    settings: SettingsDep,
    branch: Annotated[str | None, Query(description="The branch to preview; omit for main.")] = None,
) -> GcPreview:
    """The old versions `maintenance/run` would delete with the same body, and the tags that protect others.

    Requires `can_drop`. Changes nothing.
    """
    ds = await run_in_threadpool(partial(table.open, so, branch=branch))
    return await run_in_threadpool(
        maintenance.preview_gc,
        ds,
        branch=branch,
        retention_days=body.retention_days,
        retain_versions=body.retain_versions,
        readable_for=settings.vended_credential_lifetime,
    )


@table_router.post("/{id}/maintenance/run")
async def run_maintenance(
    *,
    id: str,  # noqa: ARG001
    body: GcRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    settings: SettingsDep,
    branch: Annotated[str | None, Query(description="The branch whose own versions are deleted; omit for main.")] = None,
) -> GcRunResult:
    """Delete the table's old versions and the files only they use. This cannot be undone.

    Requires `can_drop`. A tagged version is kept, and so is one that a credential the catalog issued may still be
    reading. Refused with 409 (code 14) while a tag or branch of the table is being written.
    """
    ds = await run_in_threadpool(partial(table.open, so, branch=branch))

    def _reclaim() -> GcRunResult:
        # Lance reads the tags and branches once, so one written during the delete could pin a version it deletes.
        # Lance's audit records every file it removes except the transaction files, which are recorded here.
        with table.history_held(HistoryWork.RECLAIM), stored_objects.recording_removed_transactions(store_place(branch_layout.ref_root(ds.uri, branch)), so):
            return maintenance.run_gc(
                ds,
                retention_days=body.retention_days,
                retain_versions=body.retain_versions,
                readable_for=settings.vended_credential_lifetime,
                branch=branch,
            )

    return await run_in_threadpool(_reclaim)


@table_router.post("/{id}/maintenance/disarm")
async def disarm_commit_path_cleanup(
    *,
    id: str,  # noqa: ARG001
    table: DoorTableDep,
    so: StorageOptionsDep,
    branch: Annotated[str | None, Query(description="The branch to disarm; omit for main.")] = None,
) -> CleanupDisarmed:
    """Remove every `lance.auto_cleanup.*` key from the branch's config, and answer the keys removed.

    Requires `can_maintain`. While such a key is set, Lance deletes old versions inside an ordinary commit, whatever
    should have kept them. A new version is committed only when a key was set.
    """
    version, disarmed = await run_in_threadpool(partial(maintenance_commits.disarm, table, so, branch=branch))
    return CleanupDisarmed(version=version, disarmed=disarmed)


@due_router.get("/due")
async def list_due_maintenance(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    page_token: Annotated[str | None, Query(description="Continue after this record (the previous page's `page_token`).")] = None,
) -> MaintenanceDueResponse:
    """The tables due a compaction or an index update, a page at a time, with what made each due and the policy it follows.

    The catalog runs neither job. Run each table's jobs in the order given on your own compute, and commit them through
    `POST /v1/table/{id}/version/create`.

    A table is listed when the caller holds `can_maintain` on it, under its current name. One in the trash is not listed.
    A page may be short, or empty, while more tables follow: read on while the answer has a `page_token`.
    """
    authz = decisions.authorization(context)
    maintained = await visible_pages.seen_by(authz, context, "table", relation="can_maintain")
    async with database.reading() as session:
        uuids = await maintenance_due.due_tables(session)
    if maintained is not None:
        among = set(maintained)
        uuids = [table_uuid for table_uuid in uuids if fga_ids.table_object(table_uuid) in among]
    shown: dict[str, DueTable] = {}

    async def judged_on(batch: Sequence[str]) -> list[str | None]:
        async with database.reading() as session:
            records = await maintenance_due.read_due(session, batch)
        held = [records[table_uuid] for table_uuid in batch if table_uuid in records]
        entries = [table_claims.TableRecord(location=record.location, uuid=record.uuid) for record in held]
        tables = await run_in_threadpool(table_claims.names_now, database, entries)
        for record, table in zip(held, tables, strict=True):
            if table is not None:
                shown[record.uuid] = _due_view(record, table=table)
        return [fga_ids.table_object(table_uuid) if table_uuid in shown else None for table_uuid in batch]

    page, next_token = await visible_pages.judged_rows(
        authz,
        relation="can_maintain",
        fetch=visible_pages.in_hand([(table_uuid, table_uuid) for table_uuid in uuids]),
        objects_of=judged_on,
        after=page_token or None,
        limit=limit,
    )
    return MaintenanceDueResponse(tables=[shown[table_uuid] for table_uuid in page], page_token=next_token)


def _due_view(record: maintenance_due.DueRecord, *, table: str) -> DueTable:
    """The answer for a record, under the table's current name."""
    return DueTable(
        table=table,
        uuid=record.uuid,
        version=record.version,
        compaction=record.compaction,
        indices=record.indices,
        jobs=[job.model_copy(update={"table": table}) for job in record.jobs],
        policy=record.policy,
        evaluated_at=record.evaluated_at,
    )
