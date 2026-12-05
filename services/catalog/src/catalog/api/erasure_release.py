"""The tick that releases an erasure's pinning tags and branches when their grace period ends ([[LH-178]]).

ADR 0138 requires the pending release to survive a restart, so it is a row with a due time in the catalog's database
(`catalog.services.erasure_release`), and this tick is the convergence that acts on it: level-triggered, idempotent,
late-is-free. It runs on the catalog's own timer (`catalog.api.timers`), once a window whatever the replica count, and
a tick takes each release over on the database's clock before it acts besides.

The catalog hosts it because the release is ref-plane work on a table the catalog serves, and the events it
emits are the catalog's own ref-plane verbs (`table_tag_deleted`, `table_branch_deleted`,
`table_branch_created`), untargeted as their doors emit them: the person was told by the scheduled notice.
"""

import logging
from functools import partial

import lance
from fastapi.concurrency import run_in_threadpool
from lance_namespace import LanceNamespaceError
from pydantic import BaseModel

from catalog.api.dependencies import app_wire
from catalog.api.ticks import Tick
from catalog.services import erasure_release, table_claims
from lakehouse.database import Database
from lakehouse.events.control_emit import emit_control
from lakehouse.governed import fga_ids
from lakehouse.lancekit.lance_session import fresh_session, open_dataset
from lakehouse.storage.options import StorageOptions


log = logging.getLogger(__name__)


class ErasureReleaseTick(BaseModel):
    """What one tick did."""

    changed: int = 0


def _open(location: str, storage_options: StorageOptions) -> lance.LanceDataset:
    return open_dataset(location, storage_options=storage_options.in_clear(), session=fresh_session())


async def tick(ctx: Tick) -> ErasureReleaseTick:
    """Release every due release, then announce each ref it changed."""
    settings = ctx.settings
    database = app_wire(ctx.request, "database", Database)
    changes = await run_in_threadpool(
        erasure_release.release_due,
        database,
        settings.registry_root,
        settings.storage_options(),
        now=ctx.clock(),
        open_location=partial(_open, storage_options=ctx.storage_options),
    )
    for change in changes:
        table = await run_in_threadpool(_named_now, database, change)
        await emit_control(
            ctx.control,
            action=change.action,
            object_type="table",
            object_id=fga_ids.table_object(change.table_uuid),
            object_name=table,
            actor=None,
            extra=change.extra,
        )
    log.info("erasure_release_tick", extra={"changed": len(changes)})
    return ErasureReleaseTick(changed=len(changes))


def _named_now(database: Database, change: erasure_release.RefChange) -> str:
    """The changed table as it is named now, which a rename during the grace period changed, else the name the release
    kept: the refs have changed already, so a row that cannot be read costs the event its new name, never the event."""
    try:
        return table_claims.current_name(database, change.location, change.table_uuid) or change.table
    except LanceNamespaceError as exc:
        log.warning("erasure_release_table_unread", extra={"table": change.table, "error": str(exc)[:300]})
        return change.table
