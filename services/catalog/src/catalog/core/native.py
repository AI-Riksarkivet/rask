"""Calls an operation on the native `LanceNamespace` backend, each in a trace span of its own."""

from typing import Any

from lance_namespace import LanceNamespace, UnsupportedOperationError
from opentelemetry import trace
from opentelemetry.trace import StatusCode

from catalog.core.lance_refusals import refuses_the_query
from lakehouse.problems.ns_errors import answers_as_fault, as_unsupported_if_stub


#: `DirectoryNamespace` takes these requests as a dict, and raises a `TypeError` on the model its other methods take.
_DICT_REQUEST_METHODS = frozenset({"describe_table_version", "create_table_version"})

#: The methods that raise a caller's mistake in a query as an `InternalError` or a bare `RuntimeError` (pylance 15.0.0),
#: which their doors answer as a 4xx.
_QUERY_METHODS = frozenset({"query_table", "explain_table_query_plan", "analyze_table_query_plan"})


def _as_dict(arg: object) -> object:
    """A pydantic model as a plain dict; anything else unchanged."""
    dump = getattr(arg, "model_dump", None)
    return dump() if callable(dump) else arg


tracer = trace.get_tracer(__name__)


def call(ns: LanceNamespace, method_name: str, *args: object) -> Any:  # noqa: ANN401 — the answer's model follows from the method's name
    """The backend's answer to `method_name`.

    Raises:
        UnsupportedOperationError: The backend lacks the method, or only stubs it (406).
    """
    method = getattr(ns, method_name, None)
    if method is None:
        raise UnsupportedOperationError(f"Not supported: {method_name}")
    if method_name in _DICT_REQUEST_METHODS:
        args = tuple(_as_dict(a) for a in args)
    # Lance reaches the store from native code no Python instrumentation sees, so this span is the only trace of its time.
    # Its error's text may quote the caller's expression, so the span carries the class alone.
    with tracer.start_as_current_span(f"catalog.{method_name}", record_exception=False, set_status_on_exception=False) as span:
        span.set_attribute("lance.catalog.operation", method_name)
        try:
            return method(*args)
        except Exception as exc:
            translated = as_unsupported_if_stub(exc)
            if answers_as_fault(translated) and not (method_name in _QUERY_METHODS and refuses_the_query(translated)):
                span.set_status(StatusCode.ERROR, type(translated).__name__)
                span.set_attribute("error.type", type(translated).__name__)
            if translated is exc:
                raise
            raise translated from exc
