"""The problem body every refusal carries: RFC 9457's members with the Lance Namespace spec's `code` and `error`.

Raise a `lance_namespace` error where you can. Build a response here only where nothing can be raised, as in a request layer
outside the app's handlers, or where the refusal knows its own `Retry-After`.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Final

from opentelemetry import metrics, trace
from opentelemetry.sdk.trace import ReadableSpan
from starlette.responses import JSONResponse
from starlette.types import Send

from lakehouse.process.correlation import current_trace_id


__all__ = ["PROBLEM_JSON", "occurrence", "problem_body", "problem_response", "send_problem"]

#: The RFC 9457 media type every problem body is served with.
PROBLEM_JSON = "application/problem+json"

#: The members no extension may set, `instance` included when the body has none.
_RESERVED_MEMBERS: Final = frozenset({"type", "title", "status", "detail", "code", "error", "instance"})

_answered = metrics.get_meter("lance.app").create_counter(
    "problems.answered",
    unit="{problem}",
    description="Problem bodies this process answered, by the error's name, the spec's code and the route.",
)


def occurrence() -> dict[str, str]:
    """The body's `instance`: the request's W3C trace id, which finds the log line of a generic 5xx; empty with no trace."""
    trace_id = current_trace_id()
    return {"instance": trace_id} if trace_id is not None else {}


def _count(title: str, code: int) -> None:
    """Count a problem under its route's template, which the request's span holds. A path with no route is counted without one."""
    attributes: dict[str, str | int] = {"error.type": title, "lance.app.error_code": int(code)}
    span = trace.get_current_span()
    if isinstance(span, ReadableSpan) and isinstance(route := (span.attributes or {}).get("http.route"), str):
        attributes["http.route"] = route
    _answered.add(1, attributes)


def problem_body(
    code: int,
    *,
    status: int,
    title: str,
    detail: str,
    slug: str | None = None,
    extensions: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """The problem body.

    Args:
        code: The spec's error code. A generated Lance client refuses a body without one.
        status: The HTTP status.
        title: The error's name.
        detail: The message, repeated as the spec's `error`.
        slug: The end of the `type` URI; the lower-cased title when unset, so set it for a title with a space.
        extensions: More members. One that names a member of the body is left out.
    """
    body: dict[str, object] = {
        "type": f"https://lance.org/problems/{slug or title.lower()}",
        "title": title,
        "status": status,
        "detail": detail,
        "code": int(code),
        "error": detail,
        **occurrence(),
    }
    return body | {key: value for key, value in (extensions or {}).items() if key not in _RESERVED_MEMBERS}


def problem_response(
    code: int,
    *,
    status: int,
    title: str,
    detail: str,
    slug: str | None = None,
    headers: Mapping[str, str] | None = None,
    extensions: Mapping[str, object] | None = None,
) -> JSONResponse:
    """`problem_body` as a response at `status`, counted in `problems.answered`."""
    _count(title, code)
    body = problem_body(code, status=status, title=title, detail=detail, slug=slug, extensions=extensions)
    return JSONResponse(status_code=status, content=body, media_type=PROBLEM_JSON, headers=dict(headers) if headers else None)


async def send_problem(
    send: Send,
    code: int,
    *,
    status: int,
    title: str,
    detail: str,
    slug: str | None = None,
    headers: Sequence[tuple[bytes, bytes]] = (),
) -> None:
    """Answer an ASGI request with `problem_body` at `status`, counted in `problems.answered`.

    It is for a layer outside the app's handlers.
    """
    _count(title, code)
    payload = json.dumps(problem_body(code, status=status, title=title, detail=detail, slug=slug)).encode()
    framing = [(b"content-type", PROBLEM_JSON.encode()), (b"content-length", str(len(payload)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": [*framing, *headers]})
    await send({"type": "http.response.body", "body": payload})
