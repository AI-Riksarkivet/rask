"""The process's logs: one level, from `RASK_LOG_LEVEL`, and one handler that writes every record to stdout.

Call `setup_logging` before anything else in a process.
"""

import logging
import sys
from typing import Final, Literal, override

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from lakehouse.process.correlation import CorrelationFilter


#: The packages whose loggers follow the level. Never add a client's.
_LAKEHOUSE_LOGGERS: Final = ("catalog", "maintenance", "lakehouse")
_HANDLER_NAME: Final = "rask-stdout"
_FORMAT: Final = "%(asctime)s %(levelname)-7s %(name)s [%(trace_id)s] — %(message)s"

# The fields a record carries that its caller did not pass: the ones the standard library sets, read off a real record; the
# trace id's; the four `LoggingInstrumentor` adds; and uvicorn's coloured copy of the message.
_AMBIENT_RECORD_FIELDS: Final = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "asctime",
    "message",
    "trace_id",
    "otelTraceID",
    "otelSpanID",
    "otelServiceName",
    "otelTraceSampled",
    "color_message",
}


class LogSettings(BaseSettings):
    """The process's log level."""

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO", alias="RASK_LOG_LEVEL")

    @field_validator("level", mode="before")
    @classmethod
    def _any_case(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value


class DiagnosticFormatter(logging.Formatter):
    """Write the fields a caller passed in `extra=` after the message, whole and as their `repr`.

    An exception's text may hold spaces and line breaks, which unquoted would read as another field or another record. Pass a
    secret's name in `extra=`, never its value.
    """

    @override
    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        diagnostics = " ".join(f"{name}={value!r}" for name, value in vars(record).items() if name not in _AMBIENT_RECORD_FIELDS)
        return f"{line} {diagnostics}" if diagnostics else line


def setup_logging() -> None:
    """Set the process's log level and attach the stdout handler to the root logger; safe to call again.

    The root's own level never goes below INFO, so `DEBUG` opens only the lakehouse's loggers: a library's DEBUG may write a
    credential, as botocore's writes request headers. httpx writes a line per call at INFO, which each health read would
    repeat, so it never goes below WARNING.

    Raises:
        pydantic.ValidationError: `RASK_LOG_LEVEL` names no level.
    """
    level = logging.getLevelNamesMapping()[LogSettings().level]
    for name in _LAKEHOUSE_LOGGERS:
        logging.getLogger(name).setLevel(level)
    logging.getLogger("httpx").setLevel(max(level, logging.WARNING))
    root = logging.getLogger()
    root.setLevel(max(level, logging.INFO))
    if not any(h.get_name() == _HANDLER_NAME for h in root.handlers):
        root.addHandler(_stdout_handler())


def _stdout_handler() -> logging.Handler:
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.addFilter(CorrelationFilter())
    handler.setFormatter(DiagnosticFormatter(_FORMAT))
    return handler


__all__ = ["DiagnosticFormatter", "LogSettings", "setup_logging"]
