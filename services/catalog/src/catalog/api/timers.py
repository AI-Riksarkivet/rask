"""The catalog's fixed timers. Every replica runs every loop, and the one that claims a window on the database runs its tick.

A timer with a period of zero is off. In read-only mode no timer claims a window, because every tick writes.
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
    name_steps,
    owed_steps,
)
from catalog.api.ticks import Tick
from catalog.core.config import Settings
from catalog.services.timer_windows import Timer
from lakehouse.process.supervision import Supervisor


type TickWork = Callable[[Tick], Awaitable[BaseModel]]

#: The attribute of `app.state` holding the running timers by name.
TIMERS_STATE = "timers"
EVENTS_RELAY_TIMER = "catalog-events-relay"
OWED_STEPS_TIMER = "catalog-owed-steps"
IDEMPOTENCY_EXPIRY_TIMER = "catalog-idempotency-expiry"


def _nothing() -> None:
    return None


class CatalogTimer(BaseModel):
    """One timer: its period in seconds, zero when it is off, and the tick it runs."""

    model_config = ConfigDict(frozen=True)

    period: float
    tick: TickWork
    #: Called on a replica when another replica ran the window.
    elsewhere: Callable[[], None] = _nothing


def catalog_timers(settings: Settings) -> dict[str, CatalogTimer]:
    """Each catalog timer by name."""
    return {
        # The replica that ran the tick measured the backlog, so the others drop their older reading.
        EVENTS_RELAY_TIMER: CatalogTimer(period=settings.events_relay_period_seconds, tick=events_relay.tick, elsewhere=events_relay.forget_backlog),
        OWED_STEPS_TIMER: CatalogTimer(period=owed_steps.PERIOD_SECONDS, tick=owed_steps.tick),
        IDEMPOTENCY_EXPIRY_TIMER: CatalogTimer(period=idempotency_expiry.PERIOD_SECONDS, tick=idempotency_expiry.tick),
        "catalog-erasure-release": CatalogTimer(period=settings.erasure_release_period_seconds, tick=erasure_release.tick),
        "catalog-commit-reconcile": CatalogTimer(period=settings.commit_reconcile_period_seconds, tick=commit_reconcile.tick),
        "catalog-commit-walk": CatalogTimer(period=settings.commit_walk_period_seconds, tick=commit_reconcile.walk),
        "catalog-branch-trash": CatalogTimer(period=settings.branch_trash_period_seconds, tick=branch_trash.tick),
        "catalog-manifest-reclaim": CatalogTimer(period=settings.manifest_reclaim_period_seconds, tick=manifest_reclaim.tick),
        "catalog-declaration-converge": CatalogTimer(period=settings.declaration_converge_period_seconds, tick=declaration_converge.tick),
    }


def start_timers(app: FastAPI, settings: Settings, loops: Supervisor) -> None:
    """Start a loop for every timer with a period, and publish the timers on `app.state`.

    Everything a tick works with must be on `app.state` already.
    """
    events_relay.create_series()
    commit_reconcile.create_series()
    erasure_release.create_series()
    manifest_reclaim.create_series()
    declaration_converge.create_series()
    name_steps.create_series()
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
