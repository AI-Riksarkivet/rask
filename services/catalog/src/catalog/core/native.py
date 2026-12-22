"""Calls an operation on the native `LanceNamespace` backend, each in a trace span of its own."""

from typing import Any

from lance_namespace import LanceNamespace, UnsupportedOperationError
from opentelemetry import trace

from lakehouse.problems.ns_errors import as_unsupported_if_stub


#: `DirectoryNamespace` takes these requests as a dict, and raises a `TypeError` on the model its other methods take.
_DICT_REQUEST_METHODS = frozenset({"describe_table_version", "create_table_version"})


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
    with tracer.start_as_current_span(f"catalog.{method_name}") as span:
        span.set_attribute("lance.catalog.operation", method_name)
        try:
            return method(*args)
        except Exception as exc:
            translated = as_unsupported_if_stub(exc)
            if translated is exc:
                raise
            raise translated from exc
