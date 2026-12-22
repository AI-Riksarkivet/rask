"""Waits for a service before a suite decides it is not there.

A service that is slow or restarting would otherwise skip a suite that should have run. One long timeout would not do, since
a restart refuses the connection at once.
"""

import time
from collections.abc import Callable

import pytest
import requests


#: How long one attempt waits for an answer.
ATTEMPT_TIMEOUT_SECONDS = 15.0

#: How long to keep trying before calling a target absent. A new pod is ready within about 30 s, so less would skip a
#: suite during an ordinary rollout.
BUDGET_SECONDS = 60.0

#: The pause between attempts.
INTERVAL_SECONDS = 3.0


def wait_until_live(
    url: str,
    *,
    probe: Callable[[str, float], object],
    budget_seconds: float = BUDGET_SECONDS,
    interval_seconds: float = INTERVAL_SECONDS,
    attempt_timeout_seconds: float = ATTEMPT_TIMEOUT_SECONDS,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, float, str]:
    """Poll `url` until it answers or the budget is spent.

    `probe` raises while the service is not up. A test passes `now` and `sleep` of its own to run without waiting.

    Returns:
        `(live, waited_seconds, last_error)`.
    """
    started = now()
    last_error = ""
    while True:
        try:
            probe(url, attempt_timeout_seconds)
        except Exception as exc:  # noqa: BLE001 — any failure is "not up yet"; the reason is reported
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            return True, now() - started, ""
        waited = now() - started
        # Checked after the attempt, so even a zero budget asks once.
        if waited >= budget_seconds:
            return False, waited, last_error
        sleep(interval_seconds)


def _answers_ok(url: str, timeout: float) -> None:
    requests.get(url, timeout=timeout).raise_for_status()


def skip_unless_live(url: str, *, what: str, probe: Callable[[str, float], object] = _answers_ok) -> None:
    """Skip the calling test unless `url` answers within the budget. Under `--require-live` the skip fails the run."""
    live, waited, error = wait_until_live(url, probe=probe)
    if not live:
        pytest.skip(f"{what} not reachable at {url} after {waited:.0f} s: {error}")
