"""Turns Lance's failures into the spec's typed errors, so a caller's mistake is a 4xx and a store failure stays a 5xx.

pylance raises a caller's mistake as a bare `ValueError`, `OSError` or `RuntimeError` that only its text tells apart, and
the class differs between operations for the same mistake. Each translator here therefore matches on text, and lets a
failure it does not recognise pass unchanged. A pylance upgrade that rewords a message turns its 4xx back into a 500.

Lance's text repeats the caller's expression, which can name a person, and the row's own value where a cast failed. A log
line here therefore names the failure's class and the request's action, never the text.
"""

import logging
import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager

from lance_namespace import (
    ConcurrentModificationError,
    InternalError,
    InvalidInputError,
    LanceNamespaceError,
    ServiceUnavailableError,
    TableBranchAlreadyExistsError,
    TableBranchNotFoundError,
    TableColumnNotFoundError,
    TableSchemaValidationError,
    TableTagAlreadyExistsError,
    TableTagNotFoundError,
    TableVersionNotFoundError,
)

from lakehouse.lancekit.commit_verdict import CommitVerdict, classify_commit_failure, is_retryable_conflict
from lakehouse.storage.outage import reads_as_store_outage


__all__ = [
    "caller_query",
    "caller_sql",
    "clean_lance_message",
    "column_op",
    "malformed_ref",
    "raise_if_store_outage",
    "ref_errors",
    "write_schema_errors",
]

log = logging.getLogger(__name__)


#: Lance's prefix on most failures of an expression the caller wrote.
_USER_INPUT_MARKER = "Invalid user input"


#: An expression Lance ran and a row's value refused: a cast that fails, or a division by zero. Lance does not mark it as
#: the caller's, and a cast's text repeats the value (pylance 15.0.0): "Arrow error: Cast error: Cannot cast string '…' to
#: value of Int64 type" from a filter, "LanceError(Arrow): Cast error: …" from an update's or a new column's expression.
_VALUE_REFUSED = re.compile(r"(?:Arrow error|LanceError\(Arrow\)): (?:Cast error|Divide by zero error)")
_VALUE_REFUSED_DETAIL = "the expression could not be evaluated on a row's value: a cast that fails, or a division by zero"

#: The source location Lance writes after each error, `, /home/runner/work/lance/.../planner.rs:150:14`. A nested error
#: holds one per layer, so it can sit in the middle of the text.
_RUST_SOURCE_LOCATION = re.compile(r",\s*/\S+?\.rs:\d+:\d+")


def clean_lance_message(message: str) -> str:
    """Lance's text without its `Invalid user input` prefix and its Rust source locations, which no caller should see."""
    body = message.split(_USER_INPUT_MARKER, 1)[1].lstrip(": ") if _USER_INPUT_MARKER in message else message
    return _RUST_SOURCE_LOCATION.sub("", body).strip()


@contextmanager
def caller_sql(action: str) -> Generator[None]:
    """Answer a failure of the caller's own SQL, in an update or a delete, as a 400 that carries Lance's message.

    An expression a row's value refused is answered without that value.

    Raises:
        InvalidInputError: Lance refused the expression, or a row's value did.
    """
    try:
        yield
    except (ValueError, OSError) as exc:
        message = str(exc)
        value_refused = _VALUE_REFUSED.search(message) is not None
        if _USER_INPUT_MARKER not in message and not value_refused:
            raise
        detail = _VALUE_REFUSED_DETAIL if value_refused else clean_lance_message(message)
        log.info("user_sql_rejected", extra={"action": action, "error_type": type(exc).__name__})
        raise InvalidInputError(f"{action}: {detail}") from exc


#: How a query's refusal is marked (pylance 13): `query_table` raises an `InternalError` with the second, in Rust's debug
#: form, and the two plan calls raise a `RuntimeError` with the first.
_QUERY_INPUT_MARKERS = (_USER_INPUT_MARKER, "InvalidInput {")


#: A column the table lacks, in either form: `No field named nope.` or
#: `FieldNotFound { field: Column { relation: None, name: "nope" }`.
_QUERY_MISSING_FIELD = re.compile(r'No field named (?P<display>[^\s.]+)|FieldNotFound \{ field: Column \{ relation: [^,]*, name: "(?P<debug>[^"]+)"')


#: Lance's message in the debug form: `InvalidInput { source: "<message>", location: ... }`.
_QUERY_DEBUG_SOURCE = re.compile(r'InvalidInput \{ source: "(?P<source>(?:[^"\\]|\\.)*)"')


@contextmanager
def caller_query(action: str) -> Generator[None]:
    """Answer Lance's refusal of a caller's query as the caller's mistake.

    The raw text names the table's storage location, so only a cleaned part of it is answered.

    Raises:
        TableColumnNotFoundError: The query names a column the table lacks (404).
        InvalidInputError: Lance refused the query for another reason, or a row's value did (400).
    """
    try:
        yield
    except (InternalError, RuntimeError, ValueError, OSError) as exc:
        message = str(exc)
        value_refused = _VALUE_REFUSED.search(message) is not None
        if not value_refused and not any(marker in message for marker in _QUERY_INPUT_MARKERS):
            raise
        log.info("caller_query_rejected", extra={"action": action, "error_type": type(exc).__name__})
        if value_refused:
            raise InvalidInputError(f"{action}: {_VALUE_REFUSED_DETAIL}") from exc
        if (missing := _QUERY_MISSING_FIELD.search(message)) is not None:
            raise TableColumnNotFoundError(f"{action}: the table has no column {missing.group('display') or missing.group('debug')!r}") from exc
        if (debug := _QUERY_DEBUG_SOURCE.search(message)) is not None:
            detail = debug.group("source").replace('\\"', '"').replace("\\\\", "\\")
        else:
            detail = message.rsplit(_USER_INPUT_MARKER, 1)[-1]
        raise InvalidInputError(f"{action}: {clean_lance_message(detail.lstrip(': '))}") from exc


#: Lance's refusal of rows whose schema is not the table's.
_WRITE_SCHEMA_MARKER = "append with different schema:"


#: Lance giving up on a write that kept losing to others (pylance 13). Nothing was committed.
_WRITE_GAVE_UP_MARKER = "too many concurrent writers"


@contextmanager
def write_schema_errors() -> Generator[None]:
    """Give an in-process write the errors the native backend answers for the same failures.

    Raises:
        TableSchemaValidationError: The rows do not match the table's schema (400).
        ConcurrentModificationError: The table was too busy, or a commit landed that Lance cannot rebase the write over.
            Nothing was written, so the write may be sent again (409).
    """
    try:
        yield
    except OSError as exc:
        message = str(exc).lower()
        verdict = classify_commit_failure(exc)
        if verdict is CommitVerdict.INCOMPATIBLE or (verdict is CommitVerdict.RETRYABLE_CONFLICT and is_retryable_conflict(exc)):
            raise ConcurrentModificationError(f"{clean_lance_message(str(exc))} Nothing was written, so send the write again") from exc
        if _WRITE_GAVE_UP_MARKER in message:
            raise ConcurrentModificationError(
                "the table took too many concurrent writes for this one to commit; nothing was written, so send the write again"
            ) from exc
        if _WRITE_SCHEMA_MARKER not in message:
            raise
        raise TableSchemaValidationError(clean_lance_message(str(exc))) from exc


#: The ways Lance says a column does not exist.
_COLUMN_NOT_FOUND = re.compile(r"does not exist in the dataset|field '[^']*' not found", re.IGNORECASE)


#: Mistakes of the caller that Lance reports without its `Invalid user input` prefix. The last is a re-type to a timestamp
#: whose zone does not exist: which zones exist is Lance's to say.
_COLUMN_BAD_REQUEST = re.compile(
    r"cannot drop all columns|primary key column and all its ancestors must not be nullable|parser error: invalid timezone", re.IGNORECASE
)


#: Messages that already list the table's columns.
_LISTS_FIELDS = re.compile(r"valid fields|available fields", re.IGNORECASE)


@contextmanager
def column_op(action: str, fields: Sequence[str] = ()) -> Generator[None]:
    """Answer a failed column operation (add, alter, drop, field metadata) with the spec's error.

    `fields` are the table's columns, added to the answer when Lance's own text does not list them.

    Raises:
        TableColumnNotFoundError: The operation names a column that does not exist (404).
        ConcurrentModificationError: The commit lost a race and may be retried (409).
        InvalidInputError: Lance or a row's value refused the request, or the table was replaced meanwhile and a retry
            would be wrong (400).
    """
    try:
        yield
    except LanceNamespaceError:
        raise
    except (ValueError, OSError) as exc:
        message = str(exc)
        detail = clean_lance_message(message)
        # First, because the conflict check below looks for words such as `concurrent`, which may be a column's name.
        if _COLUMN_NOT_FOUND.search(message):
            if fields and not _LISTS_FIELDS.search(detail):
                detail = f"{detail}. Valid fields are {', '.join(fields)}"
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            raise TableColumnNotFoundError(f"{action}: {detail}") from exc
        verdict = classify_commit_failure(exc)
        if verdict is CommitVerdict.RETRYABLE_CONFLICT:
            raise ConcurrentModificationError(f"{action}: {detail} — re-read the table version and retry") from exc
        if verdict is CommitVerdict.INCOMPATIBLE:
            raise InvalidInputError(
                f"{action}: {detail} — this is NOT retryable: the table changed underneath it (e.g. a concurrent overwrite). "
                "Re-read the current version and re-plan; do not retry this operation"
            ) from exc
        if _USER_INPUT_MARKER in message or _COLUMN_BAD_REQUEST.search(message):
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            raise InvalidInputError(f"{action}: {detail}") from exc
        if _VALUE_REFUSED.search(message):
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            raise InvalidInputError(f"{action}: {_VALUE_REFUSED_DETAIL}") from exc
        raise


def raise_if_store_outage(exc: BaseException, *, table: str) -> None:
    """Raise 503 when `exc` is a store that did not answer a read of the table's change window; otherwise return.

    Answered as a window that cannot be followed, an outage would send the consumer to read the whole table again.

    Raises:
        ServiceUnavailableError: `exc` is an object-store outage.
    """
    if reads_as_store_outage(exc):
        raise ServiceUnavailableError(f"the object store did not answer reading the change window on table {table}") from exc


#: A ref operation that failed on its version. The ref API says the first; a branch create reaches the store first and
#: says the second (pylance 10).
_REF_VERSION_MISSING_MARKERS = ("version not found", ".manifest was not found")


#: A ref that is missing or already exists, with the noun Lance names. The noun decides the error, because a tag operation
#: on a branch can fail on the branch, and because a tag may itself be named `branch`.
_REF_FAILURE_RE = re.compile(r"ref (?P<failure>not found|conflict) error:\s*(?P<noun>tag|branch)\b", re.IGNORECASE)


#: Lance's refusal of a malformed tag or branch name.
_REF_INVALID_MARKER = "ref is invalid:"


def malformed_ref(exc: Exception, *, kind: str, name: str) -> InvalidInputError | None:
    """The refusal of ``name`` when ``exc`` is Lance refusing it as no ref's name, else ``None``."""
    message = str(exc)
    if _REF_INVALID_MARKER not in message.lower():
        return None
    return InvalidInputError(f"invalid {kind} name {name!r}: {clean_lance_message(message)}")


def _classify_ref_error(exc: Exception, *, kind: str, name: str, invalid_name: str | None = None) -> Exception:
    """The spec's error for a failed tag or branch operation, or `exc` itself when it is not recognised."""
    message = str(exc)
    if (malformed := malformed_ref(exc, kind=kind, name=name if invalid_name is None else invalid_name)) is not None:
        return malformed
    if any(marker in message.lower() for marker in _REF_VERSION_MISSING_MARKERS):
        # Lance's text names the manifest's storage path, so none of it is answered.
        return TableVersionNotFoundError(f"no such version for {kind} {name!r}")
    match = _REF_FAILURE_RE.search(message)
    if match is None:
        return exc
    noun = match.group("noun").lower()
    if match.group("failure").lower() == "conflict":
        if noun == "branch":
            return TableBranchAlreadyExistsError(f"branch {name!r} already exists")
        return TableTagAlreadyExistsError(f"tag {name!r} already exists")
    if noun == "branch":
        return TableBranchNotFoundError(f"branch {name!r} not found")
    return TableTagNotFoundError(f"tag {name!r} not found")


@contextmanager
def ref_errors(kind: str, name: str, *, invalid_name: str | None = None) -> Generator[None]:
    """Answer a failed tag or branch operation with the spec's error: not found, already exists or a malformed name.

    `invalid_name` is the name a malformed-name refusal reports when it is not `name`: a branch create passes its source as
    `name` and the new branch here.
    """
    try:
        yield
    except (ValueError, OSError, RuntimeError) as exc:  # `tags.update` refuses an empty name as a RuntimeError (pylance 15.0.0)
        translated = _classify_ref_error(exc, kind=kind, name=name, invalid_name=invalid_name)
        if translated is exc:
            raise
        log.info("ref_operation_refused", extra={"kind": kind, "ref": name, "error": str(exc)[:500]})
        raise translated from exc
