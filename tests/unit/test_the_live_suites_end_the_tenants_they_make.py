"""A run of the live tests deletes the projects that an earlier run left behind, and no others.

It goes by the name, which holds the test's purpose and the time the project was made.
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
    """A project is deleted after six hours. One kept for a soak has the soak's time, a day here, and three days more."""
    monkeypatch.syspath_prepend(str(_E2E))
    import tenants

    monkeypatch.setattr(tenants, "SOAK_SECONDS", timedelta(days=1).total_seconds())

    assert (name in tenants.stale([name], now=_NOW)) is ended
