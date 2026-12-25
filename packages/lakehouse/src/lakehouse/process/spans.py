"""How a span of the lakehouse's own says that it failed."""

from opentelemetry.trace import Span, StatusCode


__all__ = ["mark_failed"]


def mark_failed(span: Span, error: type[BaseException]) -> None:
    """Fail `span` with the error's class alone: an error's text may quote a value, and a span leaves the process."""
    span.set_status(StatusCode.ERROR, error.__name__)
    span.set_attribute("error.type", error.__name__)
