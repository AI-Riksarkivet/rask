"""The `--require-live` option, which fails a run that skipped any test.

A live suite skips where the estate it needs is missing, and pytest counts a skip as success, so a run against half an
estate would pass having checked little. A test loads this module without `conftest.py`, which reaches for an estate.
"""

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--require-live",
        action="store_true",
        default=False,
        help="fail the run if any test was skipped — for targets that drive a live estate",
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail a run that skipped a test, naming what was skipped. A run that already failed keeps its own exit code."""
    if not session.config.getoption("--require-live") or exitstatus != 0:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = getattr(reporter, "stats", {}).get("skipped", []) if reporter is not None else []
    if not skipped:
        return
    names = sorted({str(getattr(report, "nodeid", "?")) for report in skipped})
    print(f"\n!! --require-live: {len(names)} test(s) skipped, so this drive proved less than it reported:")  # noqa: T201 — the target's own output
    for name in names:
        print(f"   skipped: {name}")  # noqa: T201
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
