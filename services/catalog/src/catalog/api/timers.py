"""The catalog's fixed timers: each tick a loop of this process, each window claimed on the catalog's database.

Every replica runs every loop, and `catalog.services.timer_windows` runs a window's tick on the replica that holds the
timer's lock and claims the window, so each tick runs once a window, on one replica at a time, whatever the replica
count. A timer runs when git gives it a period above zero. Through a read-only window
every timer is held: a tick writes (a release deletes tags and branches, a reclaim deletes versions), so it claims
nothing and runs nothing until the window ends, and the first window after it does the work.
"""

from collections.abc import Awaitable, Callable
from functools import partial

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict

from catalog.api import (
    branch_trash,
    commit_reconcile,
    declaration_converge,
    erasure_release,
    events_relay,
    idempotency_expiry,
    manifest_reclaim,
    owed_steps,
)
from catalog.api.ticks import Tick
from catalog.core.config import Settings
from catalog.services.timer_windows import Timer
from lakehouse.process.supervision import Supervisor


type TickWork = Callable[[Tick], Awaitable[BaseModel]]

#: Where the app keeps the timers it runs, by name.
TIMERS_STATE = "timers"
#: The relay of the events the catalog owes the bus, which every catalog runs (its period is positive).
EVENTS_RELAY_TIMER = "catalog-events-relay"
#: The settling of each step a request claimed on a trashed object and never finished, which every catalog runs.
OWED_STEPS_TIMER = "catalog-owed-steps"
#: The deletion of the `Idempotency-Key` rows past their lifetime, which every catalog runs.
IDEMPOTENCY_EXPIRY_TIMER = "catalog-idempotency-expiry"


def _nothing() -> None:
    return None


class CatalogTimer(BaseModel):
    """One catalog timer: the period git gives it, zero for one that is off, and the tick it runs."""

    model_config = ConfigDict(frozen=True)

    period: float
    tick: TickWork
    #: What a replica drops on a window another replica ran (`catalog.services.timer_windows.Timer`).
    elsewhere: Callable[[], None] = _nothing


def catalog_timers(settings: Settings) -> dict[str, CatalogTimer]:
    """Each catalog timer by name."""
    return {
        # The relay measures what the catalog owes on each tick, so a replica another ran the window of drops its own reading.
        EVENTS_RELAY_TIMER: CatalogTimer(period=settings.events_relay_period_seconds, tick=events_relay.tick, elsewhere=events_relay.forget_backlog),
        OWED_STEPS_TIMER: CatalogTimer(period=settings.owed_steps_period_seconds, tick=owed_steps.tick),
        IDEMPOTENCY_EXPIRY_TIMER: CatalogTimer(period=settings.idempotency_expiry_period_seconds, tick=idempotency_expiry.tick),
        "catalog-erasure-release": CatalogTimer(period=settings.erasure_release_period_seconds, tick=erasure_release.tick),
        "catalog-commit-reconcile": CatalogTimer(period=settings.commit_reconcile_period_seconds, tick=commit_reconcile.tick),
        "catalog-commit-walk": CatalogTimer(period=settings.commit_walk_period_seconds, tick=commit_reconcile.walk),
        "catalog-branch-trash": CatalogTimer(period=settings.branch_trash_period_seconds, tick=branch_trash.tick),
        "catalog-manifest-reclaim": CatalogTimer(period=settings.manifest_reclaim_period_seconds, tick=manifest_reclaim.tick),
        "catalog-declaration-converge": CatalogTimer(period=settings.declaration_converge_period_seconds, tick=declaration_converge.tick),
    }


def start_timers(app: FastAPI, settings: Settings, loops: Supervisor) -> None:
    """Keep a loop of ``loops`` for every timer git gives a period, and publish each on ``app.state``.

    Called once everything a tick works with is on ``app.state``; the loops are stopped with the process's others,
    before any of it is released.
    """
    events_relay.create_series()
    commit_reconcile.create_series()
    manifest_reclaim.create_series()
    timers: dict[str, Timer] = {}
    for name, timer in catalog_timers(settings).items():
        if not timer.period:
            continue
        timers[name] = Timer(
            name,
            period=timer.period,
            work=partial(_run, app, settings, timer.tick),
            database=app.state.database,
            held=lambda: settings.maintenance_read_only,
            elsewhere=timer.elsewhere,
        )
        loops.keep(f"timer-{name}", timers[name].run)
    setattr(app.state, TIMERS_STATE, timers)


async def _run(app: FastAPI, settings: Settings, tick: TickWork) -> None:
    await tick(Tick(app, settings))
