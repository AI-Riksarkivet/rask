"""Removes the tags and branches that keep erased rows alive, once the grace period of the erasure has ended.

Each change to a tag or branch is filed as an announcement before it is made (ADR 0205). If the tick stops in between, the
change is still announced, and a tick that resumes files it under the same id, so it is announced once.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, get_args
from uuid import uuid4

from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError
from opentelemetry import metrics
from pydantic import BaseModel

from catalog.api.announcing import Announcer, get_announcer
from catalog.api.dependencies import Resolver, app_wire, get_fga_client
from catalog.api.ticks import Tick
from catalog.services import erasure_release, table_claims
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.records import table_rows
from lakehouse.records.history_holds import HistoryFencedError, HistoryWork, TableHistory


log = logging.getLogger(__name__)

#: What came of one attempt at a release.
type Outcome = Literal["released", "gone", "waiting", "claimed_elsewhere", "failed"]

_attempts = metrics.get_meter("lance.catalog").create_counter(
    "catalog.erasure_releases.attempts",
    unit="{attempt}",
    description="Attempts at releasing what pins an erasure's residual, by what came of each (`lance.catalog.outcome`): `released`, "
    "`gone` (no object is left at its location, so it ended), `waiting` (other work holds the table's history), `claimed_elsewhere` "
    "or `failed`. While one keeps failing, a tag or branch keeps the subject's bytes past the date its people were told.",
)


def create_series() -> None:
    """Export every outcome at 0, or an alert on the rate would miss the first failure."""
    for outcome in get_args(Outcome.__value__):
        _attempts.add(0, {"lance.catalog.outcome": outcome})


class ErasureReleaseTick(BaseModel):
    """How many tags and branches one tick changed."""

    changed: int = 0


async def tick(ctx: Tick) -> ErasureReleaseTick:
    """Carry out every release that is due.

    One that fails is recorded and handed back, and a later tick tries it after those attempted longer ago. One that has
    to wait for other work on the table's history is left for a later tick.

    Raises:
        ServiceUnavailableError: The database did not answer the read of what is due.
    """
    settings = ctx.settings
    database = app_wire(ctx.request, "database", Database)
    announcer = await get_announcer(
        ctx.request,
        settings=settings,
        client=await get_fga_client(ctx.request),
        database=database,
        resolver=Resolver(ctx.request, settings),
        control=ctx.control,
    )
    async with database.reading() as session:
        records = await erasure_release.due(session, now=ctx.clock())
    changed = 0
    for record in records:
        outcome, moved = await _attempt(ctx, record, database=database, announcer=announcer)
        _attempts.add(1, {"lance.catalog.outcome": outcome})
        changed += moved
    log.info("erasure_release_tick", extra={"changed": changed})
    return ErasureReleaseTick(changed=changed)


async def _attempt(ctx: Tick, record: erasure_release.ReleaseRecord, *, database: Database, announcer: Announcer) -> tuple[Outcome, int]:
    """Try `record` once, and return what came of it and how many tags and branches it changed."""
    token = uuid4().hex
    try:
        await run_in_threadpool(erasure_release.attempting, database, record)
        return "released", await _release(ctx, record, database=database, announcer=announcer, token=token)
    except erasure_release.ReleaseLostError:
        log.info("erasure_release_claimed_elsewhere", extra={"release": record.release_id})
        return "claimed_elsewhere", 0
    except erasure_release.BytesGoneError:
        log.info("erasure_release_bytes_gone", extra={"release": record.release_id, "table": record.table, "location": record.location})
        return "gone", 0
    except HistoryFencedError as exc:
        log.info("erasure_release_waits_for_a_reclaim", extra={"release": record.release_id, "table": record.table, "error_type": type(exc).__name__})
        return "waiting", 0
    except Exception as exc:  # noqa: BLE001 — one release's failure must not hold up the others
        failure = type(exc).__name__
        log.warning("erasure_release_failed", extra={"release": record.release_id, "table": record.table, "error_type": failure})
        await run_in_threadpool(erasure_release.hand_back, database, record.release_id, token=token, error=failure)
        return "failed", 0


async def _release(ctx: Tick, record: erasure_release.ReleaseRecord, *, database: Database, announcer: Announcer, token: str) -> int:
    """Carry out `record` under the claim `token`, and return how many tags and branches it changed."""
    async with _held(database, record):
        prepared = await run_in_threadpool(erasure_release.prepare, database, record, token=token, storage_options=ctx.storage_options)
        coming = await run_in_threadpool(erasure_release.coming, prepared)
        name = await run_in_threadpool(_named_now, database, prepared.claimed)
        filed = {(change.action, change.ref): _announcement(change, name=name, due_at=prepared.claimed.due_at) for change in coming}
        async with announcer.announcing(
            door="release_erasure_pins", target=fga_ids.table_object(record.table_uuid), announcements=list(filed.values())
        ) as filing:
            changes = await run_in_threadpool(erasure_release.perform, database, prepared)
            for announced in [filed[key] for change in changes if (key := (change.action, change.ref)) in filed]:
                await filing.send(announced)
    await run_in_threadpool(erasure_release.finish, database, prepared)
    return len(changes)


@asynccontextmanager
async def _held(database: Database, record: erasure_release.ReleaseRecord) -> AsyncGenerator[None]:
    """Hold the history of whichever table is at the release's location now, as creating a branch does.

    Where no table is there, as after a deregister, the release runs without a hold: nobody else can take one, and an
    erasure must not be blocked (ADR 0138).

    Raises:
        HistoryFencedError: Other work holds the table's history, or the table's row ended since it was read.
        ServiceUnavailableError: The database did not answer.
    """
    async with database.reading() as session:
        holder = await table_rows.at_path(session, record.location)
    if holder is None:
        log.info("erasure_release_unheld", extra={"release": record.release_id, "table_uuid": record.table_uuid, "location": record.location})
        yield
        return
    hold = TableHistory(database=database, table_uuid=holder.uuid).held(HistoryWork.BRANCH)
    await run_in_threadpool(hold.__enter__)
    try:
        yield
    finally:
        await run_in_threadpool(hold.__exit__, None, None, None)


def _announcement(change: erasure_release.RefChange, *, name: str, due_at: datetime) -> Announcement:
    """The event for `change`, with the evidence by which it is later judged to have happened.

    A deletion has happened once the very tag or branch it removes is gone, whatever has its name now. A branch made again
    counts once one of its name was created after the release fell due.
    """
    created = change.action == "table_branch_created"
    evidence = RefAt(
        location=change.location,
        ref="tag" if change.action == "table_tag_deleted" else "branch",
        name=change.ref,
        gone=not created,
        identifier=None if created else change.incarnation,
        since=due_at if created else None,
    )
    event = CatalogControlEvent(
        action=change.action, object_type="table", object_id=fga_ids.table_object(change.table_uuid), object_name=name, actor=None, extra=change.extra
    )
    return Announcement(evidence=evidence, message=ControlMessage(event=event))


def _named_now(database: Database, record: erasure_release.ReleaseRecord) -> str:
    """The table's name now, or the name it had when the release was recorded where the current one cannot be read."""
    try:
        return table_claims.current_name(database, record.location, record.table_uuid) or record.table
    except LanceNamespaceError as exc:
        log.warning("erasure_release_table_unread", extra={"table": record.table, "error_type": type(exc).__name__})
        return record.table
