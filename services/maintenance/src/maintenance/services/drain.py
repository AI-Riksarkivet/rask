"""Shares a capped pass's findings out over its runs, so one refused every time holds no slot from run to run.

The turn is counted from the clock, so nothing is stored between runs.
"""

import hashlib
from collections.abc import Callable, Sequence
from datetime import datetime


def window_of(checked_at: str, *, period_seconds: int) -> int:
    """The number of whole periods from the epoch to `checked_at`, an ISO 8601 time."""
    return int(datetime.fromisoformat(checked_at).timestamp()) // period_seconds


def share_of[Finding](findings: Sequence[Finding], *, cap: int, window: int, name: Callable[[Finding], str]) -> tuple[list[Finding], int]:
    """The findings the runs of `window` take, at most `cap`, and how many are left for later windows.

    Under the cap every finding is taken, in the order given. Over it, an unchanged set of `n` findings is taken whole in
    `ceil(n / cap)` consecutive windows, and two runs in one window take the same share. A set that keeps changing, or a
    schedule that skips windows, can leave a finding waiting longer.

    Args:
        findings: What the report found.
        cap: The most one run acts on.
        window: The window the report was made in (`window_of`).
        name: What tells one finding from another across runs.
    """
    if len(findings) <= cap:
        return list(findings), 0
    ordered = sorted(findings, key=lambda finding: hashlib.sha256(name(finding).encode()).digest())
    first = (window * cap) % len(ordered)
    return [ordered[(first + turn) % len(ordered)] for turn in range(cap)], len(ordered) - cap
