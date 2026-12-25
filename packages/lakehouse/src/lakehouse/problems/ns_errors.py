"""The HTTP answer to each `lance_namespace` error, and the exception handlers every service app installs.

A 5xx answers a generic detail and logs the cause, because the message may name paths, addresses and driver text. A 4xx
keeps its own message.
"""

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

from lance_namespace import (
    ConcurrentModificationError,
    ErrorCode,
    InternalError,
    LanceNamespaceError,
    ServiceUnavailableError,
    UnsupportedOperationError,
)

from lakehouse.problems.envelope import problem_response
from lakehouse.problems.spec_routes import SPEC_ERROR_STATUSES, UNSUPPORTED_STATUS, is_spec_route, structural
from lakehouse.storage.outage import reads_as_store_full, reads_as_store_outage


if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.responses import JSONResponse
    from starlette.types import Scope

__all__ = [
    "CommitOutcomeUnknownError",
    "DatabaseUnansweredError",
    "PartiallyAppliedError",
    "ProblemExtensions",
    "TransactionRolledBackError",
    "answers_as_fault",
    "as_unsupported_if_stub",
    "error_response",
    "install_problem_handlers",
    "status_for",
    "store_full",
    "store_unavailable",
]

#: The `Retry-After` of a 503 for a raised outage. A refusal that knows its own window builds its answer with that one.
_RETRY_AFTER_SECONDS: Final = 5
_RETRY: Final = frozendict({"Retry-After": str(_RETRY_AFTER_SECONDS)})

_STATUS: Final[frozendict[ErrorCode, int]] = frozendict(
    {
        # The spec's own status for it, and not 501, which is counted as a server fault.
        ErrorCode.UNSUPPORTED: 406,
        ErrorCode.NAMESPACE_NOT_FOUND: 404,
        ErrorCode.NAMESPACE_ALREADY_EXISTS: 409,
        ErrorCode.NAMESPACE_NOT_EMPTY: 409,
        ErrorCode.TABLE_NOT_FOUND: 404,
        ErrorCode.TABLE_ALREADY_EXISTS: 409,
        ErrorCode.TABLE_INDEX_NOT_FOUND: 404,
        ErrorCode.TABLE_INDEX_ALREADY_EXISTS: 409,
        ErrorCode.TABLE_TAG_NOT_FOUND: 404,
        ErrorCode.TABLE_TAG_ALREADY_EXISTS: 409,
        ErrorCode.TRANSACTION_NOT_FOUND: 404,
        ErrorCode.TABLE_VERSION_NOT_FOUND: 404,
        ErrorCode.TABLE_COLUMN_NOT_FOUND: 404,
        ErrorCode.INVALID_INPUT: 400,
        ErrorCode.CONCURRENT_MODIFICATION: 409,
        ErrorCode.PERMISSION_DENIED: 403,
        ErrorCode.UNAUTHENTICATED: 401,
        ErrorCode.SERVICE_UNAVAILABLE: 503,
        ErrorCode.INTERNAL: 500,
        ErrorCode.INVALID_TABLE_STATE: 409,
        ErrorCode.TABLE_SCHEMA_VALIDATION_ERROR: 400,
        ErrorCode.THROTTLING: 429,
        ErrorCode.TABLE_BRANCH_NOT_FOUND: 404,
        ErrorCode.TABLE_BRANCH_ALREADY_EXISTS: 409,
    }
)

# What the native directory backend says of an operation it lacks. Never add a phrase a marshalling error can hold, such
# as "is not an instance": a defect in an operation the backend has would then read as unsupported.
_UNSUPPORTED_HINTS = ("not implemented", "not supported")


def status_for(code: int) -> int:
    """The HTTP status of a numeric lance `ErrorCode`; 500 for one this map does not know."""
    try:
        return _STATUS.get(ErrorCode(code), 500)
    except ValueError:
        return 500


def answers_as_fault(exc: Exception) -> bool:
    """Whether the doors answer `exc` with a 5xx when it reaches them as it is."""
    return not isinstance(exc, LanceNamespaceError) or status_for(int(exc.code)) >= 500


def as_unsupported_if_stub(exc: Exception) -> Exception:
    """An `UnsupportedOperationError` when `exc` is the native backend saying it lacks the operation, else `exc`."""
    if isinstance(exc, LanceNamespaceError):
        return exc
    if any(hint in str(exc).lower() for hint in _UNSUPPORTED_HINTS):
        return UnsupportedOperationError(str(exc))
    return exc


class ProblemExtensions:
    """A raised error that adds RFC 9457 extension members to its problem body.

    They are how a 5xx tells the caller about its own objects while the detail stays generic, so put nothing internal in
    them. One that names a member the envelope owns is left out.
    """

    #: The members to add, keyed by their wire names.
    extensions: dict[str, object]


class PartiallyAppliedError(ProblemExtensions, ServiceUnavailableError):
    """A destructive operation that landed some of its steps and then failed (503); `extensions` name what landed.

    Raise it only where every step is idempotent, since a 503 asks the caller to send the same call again. Chain the real
    failure, which then reaches the log.
    """

    def __init__(self, message: str, *, extensions: dict[str, object]) -> None:
        super().__init__(message)
        self.extensions = extensions


class DatabaseUnansweredError(ServiceUnavailableError):
    """The catalog's database gave no connection in time, or did not answer on one (503)."""

    def __init__(self, message: str = "the catalog's database did not answer") -> None:
        super().__init__(message)


class TransactionRolledBackError(ConcurrentModificationError):
    """The catalog's database rolled a transaction back for another's sake: 409 code 14, which the same request may clear.

    It was a deadlock's victim or a serialization failure. Its own class tells it from a conflict over the caller's
    object, for code that finishes a change after the database failed it.
    """

    def __init__(self) -> None:
        super().__init__("another transaction held what this one needed, and the catalog's database rolled this one back; retry")


class CommitOutcomeUnknownError(InternalError):
    """A write whose commit began and was not seen to end, so it may have applied (ADR 0230).

    Answered 500 and never 503, which would invite a retry that applies the write twice. Clean nothing up after one.
    """


def error_response(exc: LanceNamespaceError) -> JSONResponse:
    """The answer to a raised error: its status, headers and problem body, titled by the error's class name.

    The app's handler uses it, and so must a request layer outside the app's handlers, whose exceptions pass none of them.
    """
    status = status_for(int(exc.code))
    return problem_response(
        exc.code, status=status, title=type(exc).__name__, detail=_detail(exc, status), headers=_HEADERS.get(status), extensions=_extensions(exc)
    )


#: The headers a raised error's answer carries, by status.
_HEADERS: Final[frozendict[int, frozendict[str, str]]] = frozendict(
    {
        HTTPStatus.UNAUTHORIZED: frozendict({"WWW-Authenticate": "Bearer"}),
        HTTPStatus.TOO_MANY_REQUESTS: frozendict({"Retry-After": "1"}),
        HTTPStatus.SERVICE_UNAVAILABLE: _RETRY,
    }
)


def _detail(exc: LanceNamespaceError, status: int) -> str:
    """A 4xx error's own message, and for a 5xx the status's phrase."""
    return str(exc) if status < 500 else HTTPStatus(status).phrase


def _extensions(exc: LanceNamespaceError) -> Mapping[str, object] | None:
    return exc.extensions if isinstance(exc, ProblemExtensions) else None


#: The spec's code for a status the framework produced. A 404 is left out: `TableNotFound` for a route that does not exist
#: would tell a client its table is missing.
_STATUS_CODE_FALLBACK: Final[frozendict[int, ErrorCode]] = frozendict(
    {
        400: ErrorCode.INVALID_INPUT,
        401: ErrorCode.UNAUTHENTICATED,
        403: ErrorCode.PERMISSION_DENIED,
        429: ErrorCode.THROTTLING,
        500: ErrorCode.INTERNAL,
        501: ErrorCode.UNSUPPORTED,
        503: ErrorCode.SERVICE_UNAVAILABLE,
    }
)


def store_unavailable(exc: BaseException, scope: Scope, *, log: logging.Logger) -> JSONResponse:
    """Log and answer a request the object store did not answer: 503 with a `Retry-After`."""
    log.warning("object_store_unavailable", extra={"method": scope.get("method"), "path": scope.get("path"), "error": str(exc)[:300]})
    return problem_response(ErrorCode.SERVICE_UNAVAILABLE, status=503, title="ServiceUnavailable", detail="Service Unavailable", headers=_RETRY)


def store_full(exc: BaseException, scope: Scope, *, log: logging.Logger) -> JSONResponse:
    """Log and answer a write the object store refused because its bucket is at its quota: 507 (ADR 0234).

    It has no `Retry-After`: only removed bytes or a raised quota clear it. The spec has no code for it, so it carries 17,
    service unavailable, the nearest.
    """
    log.warning("object_store_full", extra={"method": scope.get("method"), "path": scope.get("path"), "error": str(exc)[:300]})
    return problem_response(
        ErrorCode.SERVICE_UNAVAILABLE,
        status=507,
        title="InsufficientStorage",
        detail="The warehouse's object store refused the write: its storage quota is reached",
    )


def install_problem_handlers(app: FastAPI, log: logging.Logger) -> None:
    """Install the handlers that answer every error as a problem body, and declare that body in the app's schema."""
    # A process with no HTTP door does not pay FastAPI's import.
    from fastapi import Request  # noqa: PLC0415 — start-up cost
    from fastapi.exceptions import RequestValidationError  # noqa: PLC0415 — start-up cost
    from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: PLC0415 — start-up cost

    @app.exception_handler(LanceNamespaceError)
    async def handle_domain_error(request: Request, exc: LanceNamespaceError) -> JSONResponse:
        # The native backend reports a store that did not answer, or that is full, as an InternalError. An unknown outcome
        # that an outage caused stays unknown, since a 503 says that nothing was applied.
        if int(exc.code) == ErrorCode.INTERNAL and not isinstance(exc, CommitOutcomeUnknownError) and reads_as_store_outage(exc):
            return store_unavailable(exc, request.scope, log=log)
        if int(exc.code) == ErrorCode.INTERNAL and reads_as_store_full(exc):
            return store_full(exc, request.scope, log=log)
        status = status_for(int(exc.code))
        # An unsupported operation is an answer and an outage has one known cause, so neither logs a traceback. Any other
        # 5xx does, a 503 included.
        if status == status_for(ErrorCode.UNSUPPORTED):
            log.info("unsupported_operation", extra={"method": request.method, "path": request.scope["path"], "status": status})
        elif status == status_for(ErrorCode.SERVICE_UNAVAILABLE) and reads_as_store_outage(exc):
            log.warning("object_store_unavailable", extra={"method": request.method, "path": request.scope["path"], "error": str(exc)[:300]})
        elif isinstance(exc, DatabaseUnansweredError):
            log.warning("database_unavailable", extra={"method": request.method, "path": request.scope["path"], "error": str(exc.__cause__ or exc)[:300]})
        elif status >= 500:
            log.error("domain_error", extra={"method": request.method, "path": request.scope["path"], "status": status}, exc_info=exc)
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:  # noqa: ARG001
        # 400 and not FastAPI's 422, which the spec never names: a client finds one status for one code (ADR 0232).
        errors = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"], "type": e["type"]} for e in exc.errors()]
        return problem_response(
            ErrorCode.INVALID_INPUT, status=400, title="Validation Error", detail="Validation Error", slug="validation", extensions={"errors": errors}
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_framework_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:  # noqa: ARG001
        """The framework's own 404 and 405, and any explicit `HTTPException`, with the `code` a Lance client requires.

        A status the spec has no code for carries `Unsupported`: this server does not do that.
        """
        code = _STATUS_CODE_FALLBACK.get(exc.status_code, ErrorCode.UNSUPPORTED)
        phrase = HTTPStatus(exc.status_code).phrase
        raised = cast("object", exc.detail)  # FastAPI's `HTTPException` puts any value behind Starlette's `str`
        detail = raised if isinstance(raised, str) else phrase
        # The default slug is the title, whose spaces no URI may hold.
        return problem_response(code, status=exc.status_code, title=phrase, detail=detail, slug=phrase.lower().replace(" ", "-"), headers=exc.headers)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # `lakehouse.service_app.outage_answer` answers most of the store's outages before this handler. One raised after
        # the answer began, or outside that layer, arrives here.
        if reads_as_store_outage(exc):
            return store_unavailable(exc, request.scope, log=log)
        if reads_as_store_full(exc):
            return store_full(exc, request.scope, log=log)
        log.error("unhandled_error", extra={"method": request.method, "path": request.scope["path"]}, exc_info=exc)
        return problem_response(ErrorCode.INTERNAL, status=500, title="InternalError", detail=HTTPStatus.INTERNAL_SERVER_ERROR.phrase)

    _declare_problem_responses(app)


#: How the published schema names each error status a spec operation lists.
_SPEC_ERROR_DESCRIPTIONS: Final = frozendict(
    {
        "400": "Bad Request",
        "401": "Unauthorized",
        "403": "Forbidden",
        "404": "Not Found",
        "406": "Unsupported Operation",
        "409": "Conflict",
        "503": "Service Unavailable",
        "5XX": "Server Error",
    }
)

#: The published schema of the body `lakehouse.problems.envelope.problem_body` builds. Change the two together.
_PROBLEM_SCHEMA: Final = frozendict(
    {
        "type": "object",
        "required": ["type", "title", "status", "detail", "code", "error"],
        "properties": frozendict(
            {
                "type": frozendict({"type": "string"}),
                "title": frozendict({"type": "string"}),
                "status": frozendict({"type": "integer"}),
                "detail": frozendict({"type": "string"}),
                "code": frozendict({"type": "integer", "description": "The spec's error code, which a client dispatches on"}),
                "error": frozendict({"type": "string"}),
                "instance": frozendict({"type": "string", "description": "The W3C trace id of the request, which finds the error's log line"}),
                "errors": frozendict(
                    {
                        "type": "array",
                        "description": "Each field a request failed validation on",
                        "items": frozendict(
                            {
                                "type": "object",
                                "required": ["field", "message", "type"],
                                "properties": frozendict(
                                    {"field": frozendict({"type": "string"}), "message": frozendict({"type": "string"}), "type": frozendict({"type": "string"})}
                                ),
                            }
                        ),
                    }
                ),
            }
        ),
    }
)

_PROBLEM_RESPONSE_SCHEMA_NAME: Final = "ProblemDetails"
_PROBLEM_CONTENT: Final = frozendict(
    {"application/problem+json": frozendict({"schema": frozendict({"$ref": f"#/components/schemas/{_PROBLEM_RESPONSE_SCHEMA_NAME}"})})}
)
#: FastAPI's own validation schemas, which no operation names once its 422 is replaced.
_FRAMEWORK_VALIDATION_SCHEMAS: Final = ("HTTPValidationError", "ValidationError")
#: A 503's `Retry-After` in the published schema: optional, since a request past its deadline is answered without one.
_RETRY_AFTER_HEADER: Final = frozendict(
    {"Retry-After": frozendict({"description": "How many seconds to wait before retrying.", "schema": frozendict({"type": "integer"})})}
)


def _declare_problem_responses(app: FastAPI) -> None:
    """Make the published schema say what every operation answers on failure."""
    generate = app.openapi
    declared: list[dict[str, Any]] = []

    def openapi() -> dict[str, Any]:
        # The generator caches its schema and this adds to it in place, so the walk runs once a process.
        if declared:
            return declared[0]
        schema = generate()
        for path, item in schema.get("paths", {}).items():
            for method, operation in item.items():
                if isinstance(operation, dict):
                    _declare(method, path, operation.setdefault("responses", {}))
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        for name in _FRAMEWORK_VALIDATION_SCHEMAS:
            components.pop(name, None)
        components[_PROBLEM_RESPONSE_SCHEMA_NAME] = _PROBLEM_SCHEMA
        declared.append(schema)
        return schema

    # FastAPI documents assigning this attribute as the way to change the schema; its declared type is the unbound method.
    cast(Any, app).openapi = openapi


def _declare(method: str, path: str, responses: dict[str, Any]) -> None:
    """Name the problem body for each error `method path` may answer.

    A spec operation gets the statuses the spec lists for it and 406. Any other keeps a 400 in place of FastAPI's 422. Both
    get a 503, unless they declare their own, and a `default`.
    """
    if is_spec_route(method, path):
        responses.pop("422", None)
        for status in sorted(SPEC_ERROR_STATUSES.get((method.upper(), structural(path)), frozenset()) | {UNSUPPORTED_STATUS}):
            responses[status] = _problem(status)
    elif responses.pop("422", None) is not None:
        responses["400"] = {"description": "Validation Error", "content": _PROBLEM_CONTENT}
    responses.setdefault("503", _problem("503"))
    responses["default"] = {"description": "Error", "content": _PROBLEM_CONTENT}


def _problem(status: str) -> dict[str, Any]:
    """The problem body under the spec's name for `status`."""
    response = {"description": _SPEC_ERROR_DESCRIPTIONS[status], "content": _PROBLEM_CONTENT}
    return response | {"headers": _RETRY_AFTER_HEADER} if status == "503" else response
