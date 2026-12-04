"""The per-table maintenance doors: #75 on-demand garbage collection, and the tables maintenance has found due.

``maintenance/preview`` and ``maintenance/run`` are owner-gated by the router (``can_drop`` in ``authz.rungs``: reclaiming
version history is the drop rung, like the retention policy that schedules it). The preview never mutates; the run
reclaims old versions with maintenance's tag exemption. Both honour ``branch``: a branch keeps its own ``_versions``,
``_transactions`` and ``data`` under ``tree/{branch}/`` (``lance_docs/lance/format/table/branch_tag.md``), so a reclaim through a branch
handle deletes only the branch's own files (measured on pylance 11.0.0: the parent's ``data/`` stayed byte-identical
and still time-travelled), and an answer about one ref is never reported as another's.

``GET /management/v1/maintenance/due`` lists the tables a compaction or an index optimize is due on, as the
maintenance's passes wrote them (ADR 0162), to the callers that may maintain each. A bring-your-own job pulls it, runs
each table's jobs in their order on its own compute, and commits through ``version/create``, which judges the result
(``docs/MAINTENANCE-JOBS.md``).

``maintenance/disarm`` and ``maintenance/floor`` make the two commits maintenance's passes need, under the catalog's own
credential, since its vend puts nothing of a table ([[LH-575]], :mod:`catalog.services.maintenance_commits`). Both sit at
the maintainer rung (``can_maintain``), which the maintenance identity holds and every owner keeps.
"""

import asyncio
import logging
from collections.abc import Sequence
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool

from catalog.api import lineage_deps
from catalog.api.authz import decisions, visible_pages
from catalog.api.authz.context import AuthzContextDep
from catalog.api.dependencies import DatabaseDep, DoorTableDep, StorageOptionsDep
from catalog.api.security import CurrentToken
from catalog.schemas import DueTable, GcPreview, GcRequest, GcRunResult, MaintenanceDueResponse
from catalog.services import maintenance, maintenance_commits, table_claims
from lakehouse.governed import fga_ids
from lakehouse.lancekit import branch_layout
from lakehouse.maintenance_doors import CleanupDisarmed, FloorRaised, FloorRaiseRequest
from lakehouse.records import maintenance_due
from lakehouse.records.history_fences import HistoryWork
from lakehouse.storage import stored_objects


log = logging.getLogger(__name__)

#: rask's own operations, not Lance namespace ones, so they mount under `/management/v1` ([[LH-021]]) and inherit the
#: three rungs of `api/v1/router.py`.
table_router = APIRouter(prefix="/management/v1/table", tags=["maintenance"])
due_router = APIRouter(prefix="/management/v1/maintenance", tags=["maintenance"])


@table_router.post("/{id}/maintenance/preview")
async def preview_maintenance(
    *,
    id: str,
    body: GcRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    branch: Annotated[str | None, Query(description="The ref to preview. Omit for main; this door reads the ref it is given.")] = None,
) -> GcPreview:
    """Dry-run the old-version cleanup — the versions GC would reclaim + the tags protecting others. Owner-
    gated (``can_drop``); never mutates.

    ``branch`` IS HONOURED, as on every door here (see the module header), and this is the one that
    needs no containment argument: it mutates nothing —
    ``preview_gc`` reads ``ds.version``, ``ds.versions()`` and the tag and child-branch pins and returns.

    Previewing MAIN and labelling it the branch's answer is the failure this replaces, not a lesser
    version of it: the caller acts on the version list, so
    ``test_the_gc_preview_names_exactly_what_the_run_deletes.py`` compares the ANSWER, per ref, with
    what ``/run`` deletes on that ref rather than asserting which ref the door opened."""
    ds = await run_in_threadpool(partial(table.open, so, branch=branch))
    result = await run_in_threadpool(
        maintenance.preview_gc,
        ds,
        branch=branch,
        retention_days=body.retention_days,
        retain_versions=body.retain_versions,
    )
    return result


@table_router.post("/{id}/maintenance/run")
async def run_maintenance(
    *,
    id: str,
    body: GcRequest,
    table: DoorTableDep,
    so: StorageOptionsDep,
    branch: Annotated[
        str | None, Query(description="The ref to reclaim. Omit for main; a reclaim through a branch handle is scoped to that branch's own files.")
    ] = None,
) -> GcRunResult:
    """Reclaim old versions on demand (DESTRUCTIVE; tag-pinned versions are exempt). Owner-gated
    (``can_drop``) — the same bar as scheduling it via the retention policy.

    ``branch`` IS HONOURED, and the containment is the LAYOUT's rather than this door's — see the
    module header for the measurement.

    Reclaiming MAIN's history and reporting it as the branch's is the failure this replaces, and it is
    irreversible, so ``test_the_gc_run_reclaims_the_ref_the_request_names`` asserts what SURVIVED — the
    parent's data files, counted before and after — rather than which ref the door opened."""
    ds = await run_in_threadpool(partial(table.open, so, branch=branch))

    def _reclaim() -> GcRunResult:
        # [[LH-308]] Held while Lance deletes: it reads the refs once, so a tag or branch written meanwhile could pin a
        # version this deletes. A ref write holding it answers this request 409.
        # [[LH-232]] Each transaction file the cleanup removes is recorded; Lance records the rest itself.
        with table.history_held(HistoryWork.RECLAIM), stored_objects.recording_removed_transactions(branch_layout.ref_root(ds.uri, branch), so):
            return maintenance.run_gc(ds, retention_days=body.retention_days, retain_versions=body.retain_versions, branch=branch)

    return await run_in_threadpool(_reclaim)


@table_router.post("/{id}/maintenance/disarm")
async def disarm_commit_path_cleanup(
    *,
    id: str,
    table: DoorTableDep,
    so: StorageOptionsDep,
    branch: Annotated[str | None, Query(description="The ref to disarm. Omit for main.")] = None,
) -> CleanupDisarmed:
    """Remove every ``lance.auto_cleanup.*`` key from the ref, so no commit on it deletes versions inside itself ([[LH-245]]).

    Lance runs version cleanup inside a commit whose manifest carries those keys, past every hold and with nothing
    recording it; every door disarms its ref before it commits, and this is the backstop maintenance asks for a table no
    door commits on. A config-only commit, made only when a key is set; the answer names the keys it removed."""
    version, disarmed = await run_in_threadpool(partial(maintenance_commits.disarm, table, so, branch=branch))
    return CleanupDisarmed(version=version, disarmed=disarmed)


@table_router.post("/{id}/maintenance/floor")
async def raise_listing_floor(*, id: str, body: FloorRaiseRequest, table: DoorTableDep, so: StorageOptionsDep, token: CurrentToken) -> FloorRaised:
    """Commit the listing-floor stamp ``rask.maintenance.floor_raised_at`` on main: a version that changes no row, so the
    table's next cleanup can drop the manifests beneath it and with them the floor Lance lists its transaction and
    deletion files above ([[LH-094]]).

    The catalog stamps it on its own clock and records the caller as the version's author (ADR 0187). A ``dry_run`` is
    judged as the raise is, the caller's rung and the table's name, and commits nothing."""
    if body.dry_run:
        return FloorRaised()
    properties = lineage_deps.door_stamp(token, maintenance_commits.RAISE_LISTING_FLOOR)
    version, raised_at = await run_in_threadpool(partial(maintenance_commits.raise_listing_floor, table, so, transaction_properties=properties))
    return FloorRaised(version=version, raised_at=raised_at)


@due_router.get("/due")
async def list_due_maintenance(
    *,
    context: AuthzContextDep,
    database: DatabaseDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    page_token: Annotated[str | None, Query(description="Continue after this record (the previous page's `page_token`).")] = None,
) -> MaintenanceDueResponse:
    """The tables a compaction or an index optimize is due on, listed to a caller holding ``can_maintain`` on each: what
    made each due and the policy record that governed it. A record names its table as the table is named now, which a
    rename since its pass changed; one whose table is gone is listed to nobody, and its next pass clears it.

    Paged in the order of the records' keys, each keyed by its table's uuid: the door lists the keys and reads, names and
    judges records only as its page fills (:func:`visible_pages.judged_page`, [[LH-562]]), so a walk a page at a time reads
    each record a few times at most, where reading every record for every page grew with the square of the list."""
    root, options = context.settings.registry_root, context.settings.storage_options()
    names = sorted(await run_in_threadpool(maintenance_due.due_record_names, root, options))
    shown: dict[str, DueTable] = {}

    async def judged_on(batch: Sequence[str]) -> list[str | None]:
        records = await asyncio.gather(*(run_in_threadpool(maintenance_due.read_due_named, root, options, name) for name in batch))
        held = [(name, record) for name, record in zip(batch, records, strict=True) if record is not None]
        entries = [table_claims.TableRecord(location=record.location, uuid=record.uuid) for _, record in held]
        tables = await run_in_threadpool(table_claims.names_now, database, entries)
        for (name, record), table in zip(held, tables, strict=True):
            if table is not None:
                shown[name] = _due_view(record, table=table)
        # Judged on the uuid each record keeps ([[LH-524]]), the object the table's grants are held by.
        return [fga_ids.table_object(shown[name].uuid) if name in shown else None for name in batch]

    page, next_token = await visible_pages.judged_page(
        decisions.authorization(context),
        relation="can_maintain",
        candidates=[(name, name) for name in names],
        objects_of=judged_on,
        page_token=page_token,
        limit=limit,
    )
    return MaintenanceDueResponse(tables=[shown[name] for name in page], page_token=next_token)


def _due_view(record: maintenance_due.DueRecord, *, table: str) -> DueTable:
    """A record as the door shows it, naming its table ``table``."""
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
