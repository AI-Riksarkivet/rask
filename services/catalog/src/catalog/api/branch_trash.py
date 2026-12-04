"""The tick that deletes for good each hidden branch past its deadline, and settles each step a request left owed on a
hidden branch's row ([[LH-429]], [[LH-619]]).

A recoverable branch delete hides the branch and keeps its bytes, under a row of ``rask.hidden_branches``
(`catalog.services.hidden_branch_rows`). This tick ends that: for every row owing nothing past its deadline it runs
Lance's own branch delete at the table's location, releases the tag held on the version the branch was cut from, and
deletes the row (`catalog.services.tables.hidden_branches.purge`), a branch nested inside another first, as the delete
door removes them. A row a hide, restore or purge has owed its step for longer than a request's lease is a request cut
part-way, and is completed or undone (`hidden_branches.settle`) before the deadlines are read, except a restore while
an erasure of the table is in flight, which is deleted for good as the restore door refuses one then; a restore it completes
brings back the hidden branches inside the one restored as the door would. Each hide it completes and each branch it
brings back is announced as the doors announce them, owed with the row write that makes it true
(`hidden_branches.Telling`), naming the table as it is named now and no actor, since no request is left to name one. A
branch a pass cannot end
or settle (the store did not answer, other work holds the table's history) keeps its row for the next pass, is logged
and is counted on ``catalog.branch_trash.failed``.

Each pass reads at most :data:`BATCH_LIMIT` rows of each kind, by an index whose predicate is its filter, so a pass costs
the same however many branches are kept. It runs on the catalog's own timer (`catalog.api.timers`), once a window
whatever the replica count.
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
from lakehouse.records.control_root import ControlRoot


log = logging.getLogger(__name__)

#: How many rows of each kind one pass reads; the rest wait one period.
BATCH_LIMIT: Final = 200

_meter = metrics.get_meter("lance.catalog")
_purged = _meter.create_counter(
    "catalog.branch_trash.purged", unit="{branch}", description="Hidden branches deleted for good once past their deadline ([[LH-429]])."
)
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
    """Settle every step a request left owed past its lease, then delete for good every hidden branch past its deadline."""
    database = app_wire(ctx.request, "database", Database)
    store = table_claims.control_root(ctx.settings)
    async with database.reading() as session:
        lapsed = await hidden_branch_rows.left_owed(session, older_than=request_lease.LEASE, limit=BATCH_LIMIT)
    done = BranchTrashTick()
    now = ctx.clock()
    for hidden in lapsed:
        settled = await _attempted(hidden, partial(_settle_one, ctx, store, database, hidden=hidden, now=now), ctx=ctx, database=database, done=done)
        if settled is None or settled == "gone":
            continue
        _settled.add(1)
        done.settled += 1
    async with database.reading() as session:
        due = await hidden_branch_rows.due(session, now=now, limit=BATCH_LIMIT)
    for hidden in due:
        purge = partial(hidden_branches.purge, store, ctx.storage_options, database, hidden=hidden, due_by=now)
        if await _attempted(hidden, purge, ctx=ctx, database=database, done=done) is True:
            _purged.add(1)
            done.purged += 1
    if done.purged or done.settled or done.failed:
        log.info("branch_trash_tick", extra={"purged": done.purged, "settled": done.settled, "failed": done.failed})
    return done


def _settle_one(
    ctx: Tick, store: ControlRoot, database: Database, *, hidden: HiddenBranch, now: datetime, telling: hidden_branches.Telling
) -> hidden_branches.Settled:
    """Settle ``hidden``'s row: a restore a request left unfinished is deleted for good while an erasure of the table is
    in flight, as the restore door refuses one then, and every other step is settled. BLOCKING IO."""
    settings = ctx.settings
    if hidden.owed_step == "restore" and erasure_release.erasure_in_flight(settings.registry_root, settings.storage_options(), hidden.table_uuid):
        return "purged" if hidden_branches.purge(store, ctx.storage_options, database, hidden=hidden, telling=telling) else "gone"
    return hidden_branches.settle(store, ctx.storage_options, database, hidden=hidden, now=now, telling=telling)


async def _telling(ctx: Tick, database: Database, branch: HiddenBranch) -> hidden_branches.Telling:
    """How the timer announces what it does to ``branch``: as the catalog acting on its own, naming the table as it is
    named now, read before the step runs in the threadpool."""
    table_name = await run_in_threadpool(_named_now, database, branch)
    return await hidden_branches.telling(ctx.control, table_uuid=branch.table_uuid, table_name=table_name, actor=None)


def _named_now(database: Database, branch: HiddenBranch) -> str | None:
    """``branch``'s table as it is named now, or ``None`` where its row cannot be read: an unread row costs the event its
    name, never the event."""
    try:
        return table_claims.current_name(database, branch.location, branch.table_uuid)
    except LanceNamespaceError as exc:
        log.warning("branch_trash_table_unread", extra={"table_uuid": branch.table_uuid, "error": str(exc)[:300]})
        return None


async def _attempted[R](hidden: HiddenBranch, step: Callable[..., R], *, ctx: Tick, database: Database, done: BranchTrashTick) -> R | None:
    """What ``step`` answered for ``hidden``'s row, run in the threadpool with ``telling=`` how the timer announces it,
    or ``None`` where either failed, which is logged and counted."""
    try:
        return await run_in_threadpool(partial(step, telling=await _telling(ctx, database, hidden)))
    except Exception as exc:  # noqa: BLE001 — one branch a pass cannot end must not stop the others; the next pass tries it again
        log.error("hidden_branch_not_ended", extra={"table_uuid": hidden.table_uuid, "branch": hidden.name, "step": hidden.owed_step, "error": str(exc)[:300]})
        _failed.add(1)
        done.failed += 1
        return None
