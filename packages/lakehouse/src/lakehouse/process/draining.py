"""The drain flag, set the moment SIGTERM arrives.

uvicorn reaches a lifespan's teardown only after it has drained the requests in flight, so a flag set there alone would
leave `/readyz` answering ready through the whole drain.
"""

import asyncio
import logging
import signal
from collections.abc import Callable
from typing import TYPE_CHECKING, Final

from lakehouse.process.lifecycle import mark_draining


if TYPE_CHECKING:
    from types import FrameType

    from fastapi import FastAPI

log = logging.getLogger(__name__)


#: What `signal.getsignal` can answer, `None` (a handler installed outside Python) excluded.
type _Disposition = Callable[[int, FrameType | None], object] | int | signal.Handlers


class _Arm:
    """The app whose drain holds SIGTERM in this process, until its restore runs."""

    def __init__(self) -> None:
        self.holder: FastAPI | None = None


_ARM: Final = _Arm()


def arm_drain_on_sigterm(app: FastAPI) -> Callable[[], None]:
    """Mark `app` draining the moment SIGTERM arrives, then hand the signal on to the handler that held it.

    The signal must be handed on: under uvicorn the previous handler is what stops the server, and without it the process
    would stay up, not ready, until SIGKILL. Where the drain cannot be armed (off the main thread, or over a handler not
    installed from Python) that is logged, and the flag is set at the lifespan's teardown instead.

    Returns:
        The restore, which the lifespan must call as it ends. It puts the previous handler back and lets another app arm.

    Raises:
        RuntimeError: The drain is already armed in this process. A second arm would take the first one's handler for the
            previous one, and SIGTERM would be lost.
    """
    if _ARM.holder is not None:
        raise RuntimeError(f"the SIGTERM drain is already armed in this process, for {_ARM.holder.title!r}; one lifespan per process arms it")
    loop = asyncio.get_running_loop()
    held = signal.getsignal(signal.SIGTERM)
    if held is None:
        log.warning("SIGTERM is held by a handler not installed from Python; the drain is not armed over it")
        return lambda: None
    previous: _Disposition = held

    def _flip() -> None:
        # Runs again for a second SIGTERM, which must reach the previous handler too.
        mark_draining(app)
        log.info("drain_armed_by_sigterm")
        _hand_on(previous)

    try:
        loop.add_signal_handler(signal.SIGTERM, _flip)
    except NotImplementedError, RuntimeError, ValueError:
        log.warning("could not arm the drain on SIGTERM; the flag flips at lifespan shutdown", exc_info=True)
        return lambda: None
    _ARM.holder = app

    def _restore() -> None:
        _ARM.holder = None
        # Each step is tried whatever the other did. After a failed one the next SIGTERM may not stop the process.
        try:
            loop.remove_signal_handler(signal.SIGTERM)
        except RuntimeError, ValueError, OSError:
            log.warning("drain_restore_failed", extra={"step": "remove_signal_handler"}, exc_info=True)
        try:
            signal.signal(signal.SIGTERM, previous)
        except RuntimeError, ValueError, OSError:
            log.warning("drain_restore_failed", extra={"step": "signal"}, exc_info=True)

    return _restore


def _hand_on(previous: _Disposition) -> None:
    """Give SIGTERM the effect it had before the drain took it; an ignored one stays ignored."""
    if callable(previous):
        previous(signal.SIGTERM, None)
    elif previous == signal.SIG_DFL:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)


__all__ = ["arm_drain_on_sigterm"]
