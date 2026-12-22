"""What a lakehouse process writes to stdout, and at which level.

The tests read the line the installed handler writes. A handler of their own on the root logger would receive the record
even if the setup had installed none.
"""

import io
import logging
import re
from collections.abc import Iterator

import pytest

from lakehouse.process.log_handler import setup_logging


#: The loggers these tests move: the root, the lakehouse's own packages and a third-party library's.
_TOUCHED = ("", "catalog", "maintenance", "lakehouse", "botocore")
_TIMESTAMP = re.compile(r"^\S+ \S+ ")


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    """Puts the loggers back, pytest's own handlers on the root among them."""
    saved = {name: (list(logging.getLogger(name).handlers), logging.getLogger(name).level) for name in _TOUCHED}
    yield
    for name, (handlers, level) in saved.items():
        logging.getLogger(name).handlers, logging.getLogger(name).level = handlers, level


def _stdout_after(record: tuple[str, int], *, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The lines `record` (logger name, level) writes after the setup, without timestamps and padding."""
    stream = io.StringIO()
    monkeypatch.setattr("sys.stdout", stream)
    logging.getLogger().handlers = []

    setup_logging()

    name, level = record
    logging.getLogger(name).log(level, "canary")
    for handler in logging.getLogger().handlers:
        handler.flush()
    return [" ".join(_TIMESTAMP.sub("", line).split()) for line in stream.getvalue().splitlines()]


def test_a_service_module_record_reaches_stdout_at_the_default_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RASK_LOG_LEVEL", raising=False)

    assert _stdout_after(("catalog.api.events_relay", logging.INFO), monkeypatch=monkeypatch) == ["INFO catalog.api.events_relay [-] — canary"]


@pytest.mark.parametrize(
    ("setting", "record", "lines"),
    [
        pytest.param("WARNING", ("catalog.api", logging.INFO), [], id="warning-quiets-the-lakehouse-info"),
        pytest.param("WARNING", ("catalog.api", logging.WARNING), ["WARNING catalog.api [-] — canary"], id="warning-keeps-a-warning"),
        pytest.param("debug", ("lakehouse.storage", logging.DEBUG), ["DEBUG lakehouse.storage [-] — canary"], id="debug-opens-the-lakehouse-debug"),
        pytest.param("DEBUG", ("botocore.endpoint", logging.DEBUG), [], id="debug-leaves-a-library-at-info"),
    ],
)
def test_the_lakehouse_loggers_follow_the_level_whatever_an_import_left(
    setting: str, record: tuple[str, int], lines: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library stays at INFO under `DEBUG`, because botocore's DEBUG writes each request's headers, a session token among
    them."""
    monkeypatch.setenv("RASK_LOG_LEVEL", setting)
    for name in ("catalog", "maintenance", "lakehouse"):
        logging.getLogger(name).setLevel(logging.INFO)

    assert _stdout_after(record, monkeypatch=monkeypatch) == lines


def test_a_level_that_names_no_level_stops_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RASK_LOG_LEVEL", "VERBOSE")

    with pytest.raises(ValueError, match=r"RASK_LOG_LEVEL\n  Input should be 'DEBUG', 'INFO', 'WARNING', 'ERROR' or 'CRITICAL'"):
        setup_logging()


def test_setup_is_idempotent_so_repeated_app_builds_do_not_duplicate_lines() -> None:
    setup_logging()
    first = len(logging.getLogger().handlers)
    setup_logging()
    setup_logging()

    assert len(logging.getLogger().handlers) == first, "handlers accumulated — each log line would be emitted N times"
