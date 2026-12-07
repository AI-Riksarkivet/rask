"""Error mapping for the REST layer.

Domain exceptions are the ``lance_namespace`` error hierarchy
(``LanceNamespaceError`` with a numeric ``.code``). This module maps those codes
to HTTP statuses and RFC 9457 Problem Details, and translates the native
backend's plain "not implemented" errors into ``UnsupportedOperationError`` so
unsupported operations surface as the spec's 406 (code 0).
"""

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, cast

from lance_namespace import ErrorCode, InternalError, LanceNamespaceError, ServiceUnavailableError, UnsupportedOperationError

from lakehouse.problems.envelope import problem_response
from lakehouse.problems.spec_routes import SPEC_ERROR_STATUSES, UNSUPPORTED_STATUS, is_spec_route, structural
from lakehouse.storage.outage import reads_as_store_full, reads_as_store_outage


if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.responses import JSONResponse
    from starlette.types import Scope

#: The body and its media type are `lakehouse.problems.envelope`'s, which holds the Lance-free half of the answer and is
#: imported from there by every site that builds a response.
__all__ = [
    "CommitOutcomeUnknownError",
    "DatabaseUnansweredError",
    "PartiallyAppliedError",
    "ProblemExtensions",
    "as_unsupported_if_stub",
    "error_response",
    "install_problem_handlers",
    "status_for",
    "store_full",
    "store_unavailable",
]

#: How long a caller answered the spec's ServiceUnavailable for a raised outage waits before it retries: a few seconds, so a
#: dependency back within them (a restarted pod, a failover, the store's next credential) serves the retry, while the
#: retries do not land on a dependency still failing. The spec leaves the value to the service (`spec.yaml`,
#: ServiceUnavailableErrorResponse); a refusal that knows its own window (the signing gate, maintenance mode) builds its
#: answer with that window instead.
_RETRY_AFTER_SECONDS: Final = 5
_RETRY: Final = frozendict({"Retry-After": str(_RETRY_AFTER_SECONDS)})

_STATUS: Final[frozendict[ErrorCode, int]] = frozendict(
    {
        # 406, NOT 501, and the spec is explicit about it: `UnsupportedOperationErrorResponse` is status
        # 406 ("Not Acceptable / Unsupported Operation") on every op that lists it, and Lance's own
        # reference server maps `ErrorCode::Unsupported` to NOT_ACCEPTABLE. Owner decision Q3, 2026-09-02.
        #
        # A generated client parses either, because it dispatches on `code` — but a spec-verbatim server
        # answers 406, and the status matters to everything that is NOT that client: a 501 is retried by
        # nothing and alerted on by most things, while 406 says plainly that the request asked for
        # something this backend does not serve. It also stops an unsupported op being counted as a
        # server fault in the RED metrics.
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
        # Codes 22/23 landed with the branch ops and were MISSING here, so a missing branch answered
        # 500 ("Internal Server Error") instead of 404 — on endpoints rask actually ships
        # (`catalog/api/v1/endpoints/branches.py`). Found by the 2026-08-04 skills audit, which caught
        # the skill claiming "22 codes, all mapped" while the SDK's ErrorCode has 24. The completeness
        # test now pins the whole enum, so the NEXT spec-added code fails a test instead of a client.
        ErrorCode.TABLE_BRANCH_NOT_FOUND: 404,
        ErrorCode.TABLE_BRANCH_ALREADY_EXISTS: 409,
    }
)

# The native dir backend raises plain (untyped) errors when an op is a genuine stub. We deliberately do
# NOT include marshalling hints like "is not an instance" here: that phrase is raised by a pydantic-vs-dict
# TypeError on a backed op, and laundering it into an Unsupported answer hides a real bug (the audit caught exactly this —
# create/describe/batch-delete versions were backed but appeared unsupported). Such errors now surface as 500.
_UNSUPPORTED_HINTS = ("not implemented", "not supported")


def status_for(code: int) -> int:
    """Map a numeric lance ``ErrorCode`` to an HTTP status, defaulting to 500."""
    try:
        return _STATUS.get(ErrorCode(code), 500)
    except ValueError:
        return 500


def as_unsupported_if_stub(exc: Exception) -> Exception:
    """Return an ``UnsupportedOperationError`` if ``exc`` signals a backend stub."""
    if isinstance(exc, LanceNamespaceError):
        return exc
    if any(hint in str(exc).lower() for hint in _UNSUPPORTED_HINTS):
        return UnsupportedOperationError(str(exc))
    return exc


class ProblemExtensions:
    """RFC 9457 extension members a raised error adds to its problem body, never redefining a reserved member.

    A declared carrier, so :func:`error_response` narrows by type and a raising site typechecks. An extension is assembled
    by the raising code from what it already knows about the caller's own objects, which is how a 5xx tells the caller
    something true while its ``detail`` stays redacted. The envelope leaves out one that names a member it owns
    (:func:`lakehouse.problems.envelope.problem_body`).
    """

    #: The members to add, keyed by their wire names.
    extensions: dict[str, object]


class PartiallyAppliedError(ProblemExtensions, ServiceUnavailableError):
    """A destructive operation that landed some of its steps and then failed.

    "Partly done" is a distinct outcome from "refused" and from "done", and the one the caller can least afford to guess
    at, so the extension members name what landed. ``ServiceUnavailable`` is the honest code for it: the steps are
    idempotent, so the recovery is to re-issue the SAME call, which is what a 503 asks of a client. Chain the real
    failure (``raise … from exc``) so the cause survives in the log while the response stays redacted.
    """

    def __init__(self, message: str, *, extensions: dict[str, object]) -> None:
        super().__init__(message)
        self.extensions = extensions


class DatabaseUnansweredError(ServiceUnavailableError):
    """The catalog's database gave no connection in time, or none the server answered (`lakehouse.database`): 503 code
    17, which a retry may clear, recorded as the store's outage is, one WARN and no traceback."""

    def __init__(self, message: str = "the catalog's database did not answer") -> None:
        super().__init__(message)


class CommitOutcomeUnknownError(InternalError):
    """A write whose commit began and was not seen to end, so it may have applied (ADR 0230 §6).

    Answered 500 with code 18, never the 503 that invites a retry: a retry of a write that applied would apply it twice
    or be refused for the change it made. Nothing is cleaned up after one. The catalog's database raises it for a commit
    its answer does not prove rolled back, and the request deadline answers with its name for a door past the deadline
    whose commit had begun (`lakehouse.service_app.deadline`).
    """


def error_response(exc: LanceNamespaceError) -> JSONResponse:
    """The answer to a raised error: its status and the RFC 9457 problem+json body, titled by the error's class name, with
    the error's extension members where it carries any.

    A 5xx-mapped error answers a GENERIC ``detail``, never ``str(exc)``, so internals (paths, DSNs, driver messages)
    reach the log only. A client (4xx) error keeps its message: it is actionable and self-authored, not an internal
    leak. The app's handler answers with this, and so does a request layer that answers before or outside the app's
    handlers, since an exception raised from a layer passes none of them. A 401 names the scheme a caller must present
    (RFC 6750 § 3), and nothing about why its bearer was refused; a 429 (a raised ``ThrottlingError``) and a 503 say when
    to retry (:data:`_HEADERS`).
    """
    status = status_for(int(exc.code))
    return problem_response(
        exc.code, status=status, title=type(exc).__name__, detail=_detail(exc, status), headers=_HEADERS.get(status), extensions=_extensions(exc)
    )


#: The headers a raised error's answer carries for its status: a 401 the one scheme every governed door admits, a 503,
#: which every raised error a retry may clear is answered with, how soon to retry, and a 429 (a door at its seats), how
#: soon a seat may be free: a second, as the bulk writes' shed answers.
_HEADERS: Final[frozendict[int, frozendict[str, str]]] = frozendict(
    {
        HTTPStatus.UNAUTHORIZED: frozendict({"WWW-Authenticate": "Bearer"}),
        HTTPStatus.TOO_MANY_REQUESTS: frozendict({"Retry-After": "1"}),
        HTTPStatus.SERVICE_UNAVAILABLE: _RETRY,
    }
)


def _detail(exc: LanceNamespaceError, status: int) -> str:
    """A 4xx error's own message, and a 5xx's status in words: its message names paths, URLs and driver text, so it
    reaches the log only, and the status's own phrase tells an outage a retry may clear from a fault."""
    return str(exc) if status < 500 else HTTPStatus(status).phrase


def _extensions(exc: LanceNamespaceError) -> Mapping[str, object] | None:
    return exc.extensions if isinstance(exc, ProblemExtensions) else None


#: The spec code to stamp on a status the framework produced, where the spec HAS one for it.
#:
#: The inverse of the `ErrorCode -> status` map above, and deliberately partial: a status with no
#: domain meaning (404 on an unknown route, 405, 409 from app code) falls through to `Unsupported`,
#: which is the truthful answer for "this backend does not do that". Guessing `TableNotFound` for a
#: routing 404 would tell a client a table is missing when the OPERATION is.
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
    """The spec's answer to a request the object store did not answer (``exc``): 503 with code 17, which a retry may
    clear, saying when to retry, after one WARN record under ``log`` that names the request (``scope``). The store's own
    text reaches the log only."""
    log.warning("object_store_unavailable", extra={"method": scope.get("method"), "path": scope.get("path"), "error": str(exc)[:300]})
    return problem_response(ErrorCode.SERVICE_UNAVAILABLE, status=503, title="ServiceUnavailable", detail="Service Unavailable", headers=_RETRY)


def store_full(exc: BaseException, scope: Scope, *, log: logging.Logger) -> JSONResponse:
    """The answer to a write the object store refused because its bucket is at its quota (``exc``): 507 with code 17 and
    no ``Retry-After``, after one WARN record under ``log`` that names the request (``scope``). The store's own text
    reaches the log only.

    507 is the status a quota refusal carries (RFC 4331 §6: "the destination resource does not have sufficient space"),
    and the spec names no code for it, so it carries 17, the nearest the spec has: the service could not complete a
    valid, authorized request, and nothing about the request or the caller's grants is at fault. It clears when bytes
    are removed or the platform raises the quota, which no retry interval describes (ADR 0234).
    """
    log.warning("object_store_full", extra={"method": scope.get("method"), "path": scope.get("path"), "error": str(exc)[:300]})
    return problem_response(
        ErrorCode.SERVICE_UNAVAILABLE,
        status=507,
        title="InsufficientStorage",
        detail="The warehouse's object store refused the write: its storage quota is reached",
    )


def install_problem_handlers(app: FastAPI, log: logging.Logger) -> None:
    """Register the four problem+json exception handlers every service app shares: domain errors, validation, the
    framework's own HTTP errors, and crashes.

    One home keeps the RFC 9457 shapes, the 5xx-generic-detail policy, and the leak rules from drifting per service. FastAPI
    imports stay inside the function so non-HTTP consumers of this module never pay for them.
    """
    from fastapi import Request
    from fastapi.exceptions import RequestValidationError
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(LanceNamespaceError)
    async def handle_domain_error(request: Request, exc: LanceNamespaceError) -> JSONResponse:
        # The native backend reports an object store that did not answer as a typed InternalError (500);
        # it is the same outage `handle_unexpected_error` answers 503 for, in the backend's own dialect.
        if int(exc.code) == ErrorCode.INTERNAL and reads_as_store_outage(exc):
            return store_unavailable(exc, request.scope, log=log)
        # A write the store refused at its quota, which the backend or a door reported as its own fault (500).
        if int(exc.code) == ErrorCode.INTERNAL and reads_as_store_full(exc):
            return store_full(exc, request.scope, log=log)
        status = status_for(int(exc.code))
        # Same split as the redaction: Unsupported is the backend answering "I don't do that", so it gets
        # a plain info line. A traceback at ERROR is for faults — spending one on a capability answer is
        # what makes an unsupported op look like an outage on the dashboard.
        if status == status_for(ErrorCode.UNSUPPORTED):
            # A capability answer, not a fault: an info line, never a traceback. Keyed on the mapped
            # status rather than a literal so it follows the map.
            log.info("unsupported_operation", extra={"method": request.method, "path": request.scope["path"], "status": status})
        elif status == status_for(ErrorCode.SERVICE_UNAVAILABLE) and reads_as_store_outage(exc):
            # A store that did not answer, which the door named itself (a guard raises its refusal from the store's own
            # error): one WARN, as every other way that outage arrives is recorded. A 503 for anything else, such as this
            # deployment's view of its IdP, keeps its traceback at ERROR below, the cause an operator acts on.
            log.warning("object_store_unavailable", extra={"method": request.method, "path": request.scope["path"], "error": str(exc)[:300]})
        elif isinstance(exc, DatabaseUnansweredError):
            # The catalog's database that did not answer: one WARN naming the request and the driver's words, as the store's
            # outage is recorded. Readiness names the same outage once; a traceback per request would only repeat it.
            log.warning("database_unavailable", extra={"method": request.method, "path": request.scope["path"], "error": str(exc.__cause__ or exc)[:300]})
        elif status >= 500:
            log.exception("domain_error", extra={"method": request.method, "path": request.scope["path"], "status": status})
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # One code arrives at one status. `INVALID_INPUT` is 400 in both directions here (`_STATUS`,
        # `_STATUS_CODE_FALLBACK`), a generated Lance client dispatches on the code, and the spec names no 422
        # (`lance_docs/ns_catalog/spec.yaml`), so a body or parameter no door can read is 400 at every door (ADR 0232).
        del request
        # The shared envelope PLUS the field list as an extension member.
        errors = [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"], "type": e["type"]} for e in exc.errors()]
        return problem_response(
            ErrorCode.INVALID_INPUT, status=400, title="Validation Error", detail="Validation Error", slug="validation", extensions={"errors": errors}
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_framework_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """FastAPI's OWN 404/405 (and any explicit `HTTPException`), given the spec's `code`.

        Every error body on a `/v1` route is parsed by a generated Lance client whose `ErrorResponse`
        REQUIRES `code`. The other three handlers cover domain errors, validation and crashes; FastAPI's
        default `{"detail": "..."}` for a routing failure is a body the reference client cannot parse, so
        it reports `InternalError 18`: the server is told to be broken when in truth it does not serve
        that route.

        `Unsupported` is the honest default: neither "no such route" nor "wrong method" is a domain
        condition, and code 0 means precisely "this backend does not do that operation". A status the
        spec DOES have a code for keeps it, so an explicit `HTTPException(401)` still dispatches as
        `Unauthenticated`. The exception's own `detail` survives — that is what an operator reads.

        Order of registration does not matter: Starlette picks a handler by walking the raised
        exception's MRO, and `LanceNamespaceError` is not an `HTTPException`, so a `TableNotFound` reaches
        the domain handler and answers code 4 wherever this one is registered.
        """
        code = _STATUS_CODE_FALLBACK.get(exc.status_code, ErrorCode.UNSUPPORTED)
        detail = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
        phrase = HTTPStatus(exc.status_code).phrase
        # An explicit slug, because the default derives the `type` URI from the title and the phrases
        # carry spaces — `.../problems/method not allowed` is not a URI a client can key on.
        return problem_response(code, status=exc.status_code, title=phrase, detail=detail, slug=phrase.lower().replace(" ", "-"), headers=exc.headers)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # AN OBJECT STORE THAT DID NOT ANSWER IS AN OUTAGE, whichever bare `ValueError`/`OSError` a Lance call raised it
        # as. The app factory's layer (`lakehouse.service_app.outage_answer`) answers it before it reaches this handler,
        # which runs where the server logs it again; one reaches here only once its answer has begun, or raised outside
        # that layer, and is still recorded as the outage it is, never as a fault of this service.
        if reads_as_store_outage(exc):
            return store_unavailable(exc, request.scope, log=log)
        if reads_as_store_full(exc):
            return store_full(exc, request.scope, log=log)
        # Internals (native/Arrow/S3 error text, paths) leak via logs only — never the body.
        log.exception("unhandled_error", extra={"method": request.method, "path": request.scope["path"]})
        return problem_response(ErrorCode.INTERNAL, status=500, title="InternalError", detail=HTTPStatus.INTERNAL_SERVER_ERROR.phrase)

    _declare_problem_responses(app)


#: How the published schema names each error status a spec operation lists (``spec.yaml``'s own response names).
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

#: The problem body every refusal carries (:func:`lakehouse.problems.envelope.problem_body`): RFC 9457's keys, the spec's
#: ``ErrorResponse`` ``code`` and ``error``, the optional ``instance`` (the request's trace id, while a span is active), and
#: the ``errors`` a rask-only door's validation failure lists.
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
#: FastAPI's own validation schemas, which no operation names: a validation failure's 400 names the problem body.
_FRAMEWORK_VALIDATION_SCHEMAS: Final = ("HTTPValidationError", "ValidationError")
#: The header a door's 503 carries (:data:`_RETRY`) as the published schema names it: optional, since a request past its
#: deadline is answered 503 without one, its outcome perhaps unknown.
_RETRY_AFTER_HEADER: Final = frozendict(
    {"Retry-After": frozendict({"description": "How many seconds to wait before retrying.", "schema": frozendict({"type": "integer"})})}
)


def _declare_problem_responses(app: FastAPI) -> None:
    """Make the published schema say what every operation answers on failure: the problem body.

    A spec operation declares each error status ``spec.yaml`` lists for it and the 406 any of them may answer
    (:data:`lakehouse.problems.spec_routes.SPEC_ERROR_STATUSES`, :data:`UNSUPPORTED_STATUS`). No operation declares the
    422 FastAPI gives one that takes a body or a parameter: `handle_validation_error` answers 400, the problem body with
    its ``errors``, which any other operation declares in its place. Every operation declares a 503 naming the
    ``Retry-After`` it carries, since every door may meet an outage, and a ``default`` naming the problem body for the
    statuses it does not list. A status an operation declares itself (a probe's 503) is kept.
    """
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

    # FastAPI's own documented override point is this attribute (its `openapi()` is looked up on the
    # INSTANCE, not the class), so assigning it is the supported seam rather than a monkeypatch. The
    # cast is because the DECLARED type is the unbound `openapi(self)` while what is installed is the
    # zero-argument callable FastAPI will actually call — a type-level mismatch the framework's own
    # contract creates, not one this code could narrow away.
    cast(Any, app).openapi = openapi


def _declare(method: str, path: str, responses: dict[str, Any]) -> None:
    """Name the problem body for ``method path``'s errors in its ``responses``."""
    if is_spec_route(method, path):
        responses.pop("422", None)
        for status in sorted(SPEC_ERROR_STATUSES.get((method.upper(), structural(path)), frozenset()) | {UNSUPPORTED_STATUS}):
            responses[status] = _problem(status)
    elif responses.pop("422", None) is not None:
        responses["400"] = {"description": "Validation Error", "content": _PROBLEM_CONTENT}
    responses.setdefault("503", _problem("503"))
    responses["default"] = {"description": "Error", "content": _PROBLEM_CONTENT}


def _problem(status: str) -> dict[str, Any]:
    """The problem body under the spec's name for ``status``; a 503 names the ``Retry-After`` it carries."""
    response = {"description": _SPEC_ERROR_DESCRIPTIONS[status], "content": _PROBLEM_CONTENT}
    return response | {"headers": _RETRY_AFTER_HEADER} if status == "503" else response
