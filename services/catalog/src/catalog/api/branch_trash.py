"""Deletes for good each deleted branch that can no longer be restored, and finishes what a stopped request left half done.

A deleted branch is hidden, with its data kept, until a deadline. A request that hides, restores or purges one may stop
partway; once its lease has passed, the tick completes or undoes it. A branch that fails is left to the next tick.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Final

from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError
from opentelemetry import metrics
from pydantic import BaseModel

from catalog.api.dependencies import app_wire
from catalog.api.ticks import Tick
from catalog.services import erasure_release, hidden_branch_rows, request_lease, table_claims
from catalog.services.hidden_branch_rows import HiddenBranch
from catalog.services.tables import hidden_branches
from lakehouse.database import Database


log = logging.getLogger(__name__)

#: How many unfinished and how many expired branches one tick takes; the rest wait for the next.
BATCH_LIMIT: Final = 200

_meter = metrics.get_meter("lance.catalog")
_purged = _meter.create_counter("catalog.branch_trash.purged", unit="{branch}", description="Hidden branches deleted for good once past their deadline.")
_settled = _meter.create_counter(
    "catalog.branch_trash.settled",
    unit="{branch}",
    description="Hidden branches whose row a request cut part-way left owing a hide, restore or purge, completed or undone by the catalog.",
)
_failed = _meter.create_counter(
    "catalog.branch_trash.failed",
    unit="{branch}",
    description="Hidden branches a pass could not end or settle: each keeps its bytes and its row until a pass can.",
)


class BranchTrashTick(BaseModel):
    """What one tick did."""

    purged: int = 0
    settled: int = 0
    failed: int = 0


async def tick(ctx: Tick) -> BranchTrashTick:
    """Settle what stopped requests left owed, then delete every hidden branch past its deadline."""
    database = app_wire(ctx.request, "database", Database)
    async with database.reading() as session:
        lapsed = await hidden_branch_rows.left_owed(session, older_than=request_lease.LEASE, limit=BATCH_LIMIT)
    done = BranchTrashTick()
    now = ctx.clock()
    for hidden in lapsed:
        settled = await _attempted(hidden, partial(_settle_one, ctx, database, hidden=hidden, now=now), ctx=ctx, database=database, done=done)
        if settled is None or settled == "gone":
            continue
        _settled.add(1)
        done.settled += 1
    async with database.reading() as session:
        due = await hidden_branch_rows.due(session, now=now, limit=BATCH_LIMIT)
    for hidden in due:
        purge = partial(hidden_branches.purge, ctx.storage_options, database, hidden=hidden, due_by=now)
        if await _attempted(hidden, purge, ctx=ctx, database=database, done=done) is True:
            _purged.add(1)
            done.purged += 1
    if done.purged or done.settled or done.failed:
        log.info("branch_trash_tick", extra={"purged": done.purged, "settled": done.settled, "failed": done.failed})
    return done


def _settle_one(ctx: Tick, database: Database, *, hidden: HiddenBranch, now: datetime, telling: hidden_branches.Telling) -> hidden_branches.Settled:
    """Complete or undo the step left owed on `hidden`. Blocks.

    An unfinished restore is deleted for good while the table is being erased: the branch could bring back erased rows.
    """
    if hidden.owed_step == "restore" and erasure_release.erasure_in_flight(database, hidden.table_uuid):
        return "purged" if hidden_branches.purge(ctx.storage_options, database, hidden=hidden, telling=telling) else "gone"
    return hidden_branches.settle(ctx.storage_options, database, hidden=hidden, now=now, telling=telling)


async def _telling(ctx: Tick, database: Database, branch: HiddenBranch) -> hidden_branches.Telling:
    """How changes to `branch` are announced: with the table's current name, and no actor."""
    table_name = await run_in_threadpool(_named_now, database, branch)
    return await hidden_branches.telling(ctx.control, table_uuid=branch.table_uuid, table_name=table_name, actor=None)


def _named_now(database: Database, branch: HiddenBranch) -> str | None:
    """The current name of the branch's table, or `None` where it cannot be read, so that the change is still announced."""
    try:
        return table_claims.current_name(database, branch.location, branch.table_uuid)
    except LanceNamespaceError as exc:
        log.warning("branch_trash_table_unread", extra={"table_uuid": branch.table_uuid, "error": str(exc)[:300]})
        return None


async def _attempted[R](hidden: HiddenBranch, step: Callable[..., R], *, ctx: Tick, database: Database, done: BranchTrashTick) -> R | None:
    """Run `step` for `hidden` in the threadpool, and return its answer, or `None` where it failed."""
    try:
        return await run_in_threadpool(partial(step, telling=await _telling(ctx, database, hidden)))
    except Exception as exc:  # noqa: BLE001 — one branch a pass cannot end must not stop the others; the next pass tries it again
        log.error("hidden_branch_not_ended", extra={"table_uuid": hidden.table_uuid, "branch": hidden.name, "step": hidden.owed_step, "error": str(exc)[:300]})
        _failed.add(1)
        done.failed += 1
        return None
