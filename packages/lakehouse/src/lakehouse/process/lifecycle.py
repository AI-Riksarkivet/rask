"""The two flags on `app.state` that `/readyz` answers by: started and draining. Set and read them only through here.

A flag never set reads as "not started" and "not draining".
"""

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from starlette.datastructures import State


if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger(__name__)

_STARTED_FLAG = "startup_complete"
_DRAINING_FLAG = "shutting_down"


def mark_starting(app: FastAPI) -> None:
    """Mark the process neither started nor draining, whatever an earlier lifespan of the same app left."""
    setattr(app.state, _STARTED_FLAG, False)
    setattr(app.state, _DRAINING_FLAG, False)


def mark_started(app: FastAPI) -> None:
    """Mark the process's start-up finished."""
    setattr(app.state, _STARTED_FLAG, True)
    setattr(app.state, _DRAINING_FLAG, False)


def mark_draining(app: FastAPI) -> None:
    """Mark the process draining, and so no longer started: it must admit no new work and report itself not ready."""
    setattr(app.state, _DRAINING_FLAG, True)
    setattr(app.state, _STARTED_FLAG, False)


def is_started(app_or_state: FastAPI | State) -> bool:
    """Whether start-up has finished."""
    return bool(getattr(_state(app_or_state), _STARTED_FLAG, False))


def is_draining(app_or_state: FastAPI | State) -> bool:
    """Whether the process is draining."""
    return bool(getattr(_state(app_or_state), _DRAINING_FLAG, False))


def _state(app_or_state: FastAPI | State) -> State:
    return app_or_state if isinstance(app_or_state, State) else app_or_state.state


async def closed_quietly(close: Callable[[], Awaitable[object]]) -> None:
    """Close a client as a lifespan ends, logging a failure at DEBUG so that the closes after it still run."""
    try:
        await close()
    except Exception:
        log.debug("client_close_failed", extra={"close": getattr(close, "__qualname__", type(close).__name__)}, exc_info=True)


__all__ = ["closed_quietly", "is_draining", "is_started", "mark_draining", "mark_started", "mark_starting"]
