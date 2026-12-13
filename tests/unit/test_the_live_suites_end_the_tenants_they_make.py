"""[[XC-242]] A later session's sweep ends what an earlier one left, and only what a suite made.

Measured on the dev estate 2026-12-12: tenant ``byo-bff05627`` of a bring-your-own run on 2026-11-16 was never torn down,
its 35 objects' grants outliving it until drift repair. Which tenants a sweep ends is a function of names and a clock,
asked directly; the live session's own finaliser holds each teardown to ending everything it recorded.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


_E2E = Path(__file__).resolve().parents[1] / "e2e-py"
_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _made(intent: str, ago: timedelta) -> str:
    return f"{intent}-{_NOW - ago:%Y%m%d%H%M}-0123abcd"


@pytest.mark.parametrize(
    ("name", "ended"),
    [
        pytest.param(_made("byo", timedelta(hours=7)), True, id="a-suites-tenant-past-its-run"),
        pytest.param(_made("byo", timedelta(hours=5)), False, id="a-running-sessions-tenant"),
        pytest.param(_made("iso-a", timedelta(hours=7)), True, id="a-hyphened-intent-past-its-run"),
        pytest.param(_made("soak", timedelta(days=3, hours=23)), False, id="a-kept-drive-inside-its-grace"),
        pytest.param(_made("soak", timedelta(days=4, hours=1)), True, id="a-kept-drive-nobody-soaked"),
        pytest.param("byo-bff05627", False, id="an-unstamped-name"),
        pytest.param("analytics-exports", False, id="a-name-of-another-shape"),
        pytest.param(_made("analytics", timedelta(days=30)), False, id="a-stamp-no-suites-intent-carries"),
        pytest.param("byo-202613450000-0123abcd", False, id="a-stamp-that-is-no-date"),
    ],
)
def test_a_sweep_ends_only_the_suites_tenants_past_their_time(monkeypatch: pytest.MonkeyPatch, name: str, ended: bool) -> None:
    """A suite's name ends after six hours, a kept drive's after its soak window (a day here) and three days more; a name
    of any other shape, or a stamp no suite's intent carries, is never ended."""
    monkeypatch.syspath_prepend(str(_E2E))
    import tenants

    monkeypatch.setattr(tenants, "SOAK_SECONDS", timedelta(days=1).total_seconds())

    assert (name in tenants.stale([name], now=_NOW)) is ended
