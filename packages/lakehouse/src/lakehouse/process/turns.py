"""One trace for each turn of a background loop, so that a trace names the loop whose calls it holds.

A loop whose turn makes one call that is already traced needs none, and a dependency's health read is left out of the traces
(`lakehouse.process.health`).
"""

import asyncio
from collections.abc import Generator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span

from lakehouse.process.spans import mark_failed
from lakehouse.process.supervision import is_fault


tracer = trace.get_tracer(__name__)


@contextmanager
def turn_trace(name: str, attributes: Mapping[str, str]) -> Generator[Span]:
    """Run the block as one trace of its own, whose root span is `name`. A fault that leaves the block fails the span."""
    # The context is empty, so the turn is a root wherever its loop was started.
    with tracer.start_as_current_span(name, context=Context(), attributes=attributes, record_exception=False, set_status_on_exception=False) as span:
        try:
            yield span
        except BaseException as exc:
            if is_fault(exc):
                mark_failed(span, type(exc))
            raise


@contextmanager
def loop_turn() -> Generator[None]:
    """Run the block, or the async function this decorates, as one turn of the loop it is called on.

    The loop is named as its `Supervisor` was given it, which is its task's name.
    """
    task = asyncio.current_task()
    loop = task.get_name() if task is not None else "none"
    with turn_trace(f"loop {loop}", {"loop": loop}):
        yield


def turn_failed(error: type[BaseException]) -> None:
    """Fail the current turn for an error of this class, which its loop handles and outlives. Outside a turn this does nothing.

    Call it with no other span open: it is the innermost one that is marked.
    """
    mark_failed(trace.get_current_span(), error)


__all__ = ["loop_turn", "turn_failed", "turn_trace"]
