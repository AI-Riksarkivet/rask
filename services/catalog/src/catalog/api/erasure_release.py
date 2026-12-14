"""The tick that releases an erasure's pinning tags and branches when their grace period ends ([[LH-178]]).

ADR 0138 requires the pending release to survive a restart, so it is a row with a due time in the catalog's database
(`catalog.services.erasure_release`), and this tick is the convergence that acts on it: level-triggered, idempotent,
late-is-free. It runs on the catalog's own timer (`catalog.api.timers`), once a window whatever the replica count, and
a tick takes each release over on the database's clock before it acts besides.

The catalog hosts it because the release is ref-plane work on a table the catalog serves, and the events it
announces are the catalog's own ref-plane verbs (`table_tag_deleted`, `table_branch_deleted`,
`table_branch_created`), untargeted as their doors announce them: the person was told by the scheduled notice.

FILED BEFORE THE REFS MOVE (ADR 0205), as a door files its change: once the release's plan is recorded, each ref it is
about to change is filed on evidence the relay reads from the table's own refs (``RefAt``): a deleted tag or branch by
the incarnation it removes, a recreated branch as one created since the release fell due. A tick that stops after a
ref moved is announced by the relay of events owed, and a tick that resumes the release files the same changes under the
same ids, so each change is told once.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from uuid import uuid4

import lance
from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError
from pydantic import BaseModel

from catalog.api.announcing import Announcer, get_announcer
from catalog.api.dependencies import Resolver, app_wire, get_fga_client
from catalog.api.ticks import Tick
from catalog.services import erasure_release, table_claims
from catalog.services.announcement_intents import Announcement, ControlMessage, RefAt
from lakehouse.database import Database
from lakehouse.events.control_events import CatalogControlEvent
from lakehouse.governed import fga_ids
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.records import table_rows
from lakehouse.records.history_holds import HistoryFencedError, HistoryWork, TableHistory
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


class ErasureReleaseTick(BaseModel):
    """What one tick did."""

    changed: int = 0


def _open(location: str, storage_options: StorageOptions) -> lance.LanceDataset:
    return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())


async def tick(ctx: Tick) -> ErasureReleaseTick:
    """Release every due release, each ref it changes filed before it moves and sent once it has.

    One release failing records its error, hands its claim back and leaves the others to run. One a reclaim of its table
    holds off ([[LH-308]]) is left unclaimed for a later tick, and one another tick took first is left to it.

    Raises:
        ServiceUnavailableError: The catalog's database did not answer the read of what is due.
    """
    settings = ctx.settings
    database = app_wire(ctx.request, "database", Database)
    # A door's announcer, for a change no caller asked for: the tick's scope carries no originator and no bearer.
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
        token = uuid4().hex
        try:
            changed += await _release(ctx, record, database=database, announcer=announcer, token=token)
        except erasure_release.ReleaseLostError:
            log.info("erasure_release_claimed_elsewhere", extra={"release": record.release_id})
        except HistoryFencedError as exc:
            log.info("erasure_release_waits_for_a_reclaim", extra={"release": record.release_id, "table": record.table, "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 — one release's failure must not hold up the others
            log.warning("erasure_release_failed", extra={"release": record.release_id, "table": record.table, "error": str(exc)})
            await run_in_threadpool(erasure_release.hand_back, database, record.release_id, token=token, error=str(exc))
    log.info("erasure_release_tick", extra={"changed": changed})
    return ErasureReleaseTick(changed=changed)


async def _release(ctx: Tick, record: erasure_release.ReleaseRecord, *, database: Database, announcer: Announcer, token: str) -> int:
    """Release ``record`` for the tick ``token``: claimed and planned, each coming change filed, the refs moved and each
    change sent, then the release ended; how many refs it changed."""
    async with _held(database, record):
        prepared = await run_in_threadpool(
            erasure_release.prepare, database, record, token=token, open_location=partial(_open, storage_options=ctx.storage_options)
        )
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
    """The history of the table whose row now holds the release's location, held for a branch create while the block
    runs ([[LH-308]], [[LH-413]]), its take and its release run off the event loop.

    The release acts on the location's bytes whatever table holds them: a register there since holds them now, and a
    deregister keeps the bytes with no table to hold them, so the release runs without a hold, since nobody can take one
    there to write a ref or reclaim (ADR 0138: an erasure cannot be blocked).

    Raises:
        HistoryFencedError: Work that excludes a branch create holds that table's history, or its row ended since it was
            read; a later tick runs the release.
        ServiceUnavailableError: The catalog's database did not answer.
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
    """``change``'s untargeted event as the tick files it, landed as its ``RefAt`` reads: a deleted ref once no ref of
    its incarnation stands, a recreated branch once one of its name was created since the release fell due."""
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
    """The release's table as it is named now, which a rename during the grace period changed, else the name the release
    kept: a row that cannot be read costs the event its new name, never the event."""
    try:
        return table_claims.current_name(database, record.location, record.table_uuid) or record.table
    except LanceNamespaceError as exc:
        log.warning("erasure_release_table_unread", extra={"table": record.table, "error": str(exc)[:300]})
        return record.table
