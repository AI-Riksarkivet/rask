"""Removes the old versions of each root's `__manifest`, the table that lists its namespaces and tables.

Every namespace operation writes a new version of it, and Lance's directory namespace never removes one. Two reclaims of
one root may overlap without harm.
"""

import logging
from datetime import timedelta
from functools import partial

from fastapi.concurrency import run_in_threadpool
from opentelemetry import metrics
from pydantic import BaseModel, Field

from catalog.api.dependencies import get_database
from catalog.api.ticks import Tick
from catalog.services import manifest_reclaim
from catalog.services.manifest_reclaim import RootReclaim


log = logging.getLogger(__name__)

_meter = metrics.get_meter("lance.catalog")
_failed = _meter.create_counter(
    "catalog.manifest_reclaim.failed",
    unit="{root}",
    description="Roots whose __manifest history a reclaim tick could not reclaim: while one keeps failing,"
    " every namespace operation on it keeps a version again, and a dropped id stays readable in that history. Which root"
    " is the `manifest_reclaim_failed` log line's to say: a root's URI names a tenant's bucket, and a series per root"
    " grows with the estate.",
)


def create_series() -> None:
    """Export the failure counter at 0, or an alert on the rate would miss the first failure."""
    _failed.add(0)


class ManifestReclaimTick(BaseModel):
    """What one tick did."""

    reclaimed: list[RootReclaim] = Field(default_factory=list)
    failed: int = 0


async def tick(ctx: Tick) -> ManifestReclaimTick:
    """Remove the versions older than `manifest_retain_seconds` from each root; one that fails is left to the next tick."""
    settings = ctx.settings
    older_than = timedelta(seconds=settings.manifest_retain_seconds)
    done_this_tick = ManifestReclaimTick()
    for root in await manifest_reclaim.roots(await get_database(ctx.request), settings):
        try:
            done = await run_in_threadpool(partial(manifest_reclaim.reclaim, root, settings.storage_options(), older_than=older_than))
        # pylance 13 raises every Lance error as one of these three.
        except OSError, ValueError, RuntimeError:
            log.warning("manifest_reclaim_failed", extra={"root": root}, exc_info=True)
            _failed.add(1)
            done_this_tick.failed += 1
            continue
        if done is not None:
            log.info("manifest_reclaimed", extra=done.model_dump())
            done_this_tick.reclaimed.append(done)
    return done_this_tick
