"""Turns Lance's failures into the spec's typed errors, so a caller's mistake is a 4xx and a store failure stays a 5xx.

pylance raises a caller's mistake as a bare `ValueError`, `OSError` or `RuntimeError` that only its text tells apart, and
the class differs between operations for the same mistake. Each translator here therefore matches on text, and lets a
failure it does not recognise pass unchanged. A pylance upgrade that rewords a message turns its 4xx back into a 500.

Lance's text repeats the caller's expression, which can name a person, and the row's own value where a cast failed. A log
line here therefore names the failure's class and the request's action, never the text.
"""

import logging
import re
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from enum import StrEnum

import lance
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
    UnsupportedOperationError,
)
from pydantic import BaseModel, ConfigDict

from lakehouse.lancekit.commit_verdict import CommitVerdict, classify_commit_failure, is_retryable_conflict
from lakehouse.storage.outage import reads_as_store_outage


__all__ = [
    "caller_query",
    "caller_sql",
    "clean_lance_message",
    "column_op",
    "lost_to_other_writers",
    "malformed_ref",
    "raise_if_store_outage",
    "ref_errors",
    "refuses_the_query",
    "refuses_the_write",
    "shortened",
    "write_schema_errors",
]

log = logging.getLogger(__name__)


#: What Lance puts before an error it passes on, in front of the error's own kind.
_WRAPPERS = re.compile(
    r"(?:(?:External|Wrapped) error: |Commit result for version \d+ is unknown: [^:]+: "
    r"|Namespace error: Failed to [\w ]+ at '[^']*': |Internal error: (?:Failed to [\w ]+: )?|Invalid input: (?:Invalid [\w ]+: )?)*"
)


#: Lance writes an error in one of two forms, `<kind>: <text>, <place>` and `<Kind> { source: <text>, location: … }`. The
#: kind is read only where the error starts, since the text repeats what the caller sent.
_KIND = re.compile(
    r"(?P<display>Invalid user input|Query Execution error|Not supported|LanceError\((?:Schema|Arrow|Index|IO)\)): "
    r"|(?P<debug>InvalidInput|Execution|NotSupported|Schema|Arrow|Index|IO) \{ (?:source|message): "
)


#: The kind of an error that another one repeats in its text.
_INNER_KIND = re.compile(r"\b(?:Invalid user input|Query Execution error|LanceError\(\w+\)): ")


#: The source files an error passed through, the last things Lance writes in either form. The namespace adds its own behind
#: the one that raised the error (pylance 15.0.0).
_PLACES = re.compile(
    r"(?:, (?:location: )?/[^\s,:]+\.rs:\d+:\d+)+\Z"
    r'|(?:, location: Location \{ file: "[^"]+", line: \d+, column: \d+ \}[^"]*)+\Z'
)


#: The files of Lance that read what is stored. What they refuse is a damaged file and never the caller's mistake, though
#: Lance calls some of it invalid input, and a deletion file it cannot read a parser error. Without a place at its end a
#: message is judged by its kind alone (pylance 15.0.0).
_READS_WHAT_IS_STORED = ("/rust/lance-file/src/reader", "/rust/lance-table/src/io/", "/rust/lance-encoding/")


#: The files among them that also refuse the rows a caller stores.
_REFUSES_ROWS = ("/rust/lance-encoding/src/compression.rs", "/structural_encoder.rs")


#: The files an expression's failure comes from. A damaged page fails in one of the readers instead (pylance 15.0.0).
_RUNS_EXPRESSIONS = (
    "/rust/lance/src/dataset/scanner.rs",
    "/rust/lance/src/dataset/schema_evolution.rs",
    "/rust/lance-datafusion/src/",
    "/library/core/src/ops/function.rs",
)


#: One source location, which a nested error also has in the middle of its text.
_RUST_SOURCE_LOCATION = re.compile(r",\s*(?:location: )?/[^\s,:]+\.rs:\d+:\d+")


#: An error of Arrow's that a value causes.
_VALUE_ERROR = re.compile(r"(?:Cast|Divide by zero|Arithmetic overflow|Compute|Parser) error")


#: An expression that fails when Lance runs it. A filter runs after its batch was read, so whatever fails in it is the
#: caller's.
_EXPRESSION_ERROR = re.compile(rf"Error applying filter expression to batch: |Execution error: |Error during planning: |Arrow error: {_VALUE_ERROR.pattern}")


#: What an expression's failure is also called. Only its place tells it from a fault of Lance's own or of the table.
_EXPRESSION_OR_FAULT = re.compile(r'"?(?:Invalid argument error|Internal error): |Internal\("')


#: Mistakes in an expression that come without a kind: a regular expression that is none, and pyarrow's refusal of a type.
_WITHOUT_A_KIND = re.compile(r"(?:External \{ source: Syntax\(\s*~+\s*)?(?=regex parse error:|Decimal precision out of range)")


#: What Lance, Arrow and DataFusion put before the reason an expression failed.
_BEFORE_THE_REASON = re.compile(
    r"(?:(?:Error applying filter expression to batch|(?:Execution|Internal|External|Arrow|Cast|Compute|Parser|Invalid argument) error"
    r"|Error during planning): )*"
)


#: DataFusion adds this to a refusal of a wrong argument too.
_BUG_REPORT = re.compile(r"\.?\n?This issue was likely caused by a bug in DataFusion's code\.[^,]*?/issues")


_NO_FIELD_INSIDE = re.compile(r"(?:Error applying filter expression to batch: )?Execution error: Cannot access field at argument")
_NO_FIELD_INSIDE_DETAIL = (
    "the expression reads a field inside a column that is not a struct; read a value inside a JSON column with a function, "
    "such as json_extract_string(data, '$.user.name') in a filter"
)


#: What a geometry function says of a value that is no geometry. It comes without a kind or a place (pylance 15.0.0).
_NO_GEOMETRY = re.compile(r"(?:Data not conforming to GeoArrow specification|WKT error): |External \{ source: (?:InvalidGeoArrow|Wkt)\(")
_NO_GEOMETRY_DETAIL = "a geometry function was given a value that is no geometry; give it a geometry column, or text such as 'POINT(1 2)'"


#: Arrow's refusal of a null in a column that takes none. A merge passes it on without a kind or a place.
_NULL_REFUSED = re.compile(r"Invalid argument error: (?=Column '(?s:.*)' is declared as non-nullable)")


_NO_AGGREGATE = re.compile(r"(?:This feature is not implemented: )?Physical plan does not support logical expression")


#: The ways Lance says that a column does not exist, each at the start of its text (pylance 15.0.0).
_MISSING_COLUMN = re.compile(
    r"(?:(?:Invalid user input|Error parsing function|Failed to parse \w+ condition|Error during planning|Schema error): )*"
    r"(?:"
    r'No field named (?P<sql>(?:"(?:[^"]|"")*"|[^\s".]+)(?:\.(?:"(?:[^"]|"")*"|[^\s".]+))*)\.(?=\s|\Z)'
    r'|SchemaError\(FieldNotFound \{ field: Column \{ relation: (?:None|Some\(Bare \{ table: "(?P<table>[^"]*)" \}\)), name: "(?P<name>(?:[^"\\]|\\.)*)"'
    r"|FTS field '(?P<parent>(?s:.+?))' does not contain child '(?P<child>(?s:.+?))'"
    r"|(?:Merge insert key column|FTS field path|[Cc]olumn|Field) (?P<quote>['\"]?)(?P<path>(?s:.+?))(?P=quote)"
    r" (?:does not exist in (?:the dataset|dataset schema|schema)|not found(?:(?P<in_struct> in struct)|\.))"
    r")"
)


#: A Rust value Lance prints inside its text, from its type's name on.
_RUST_VALUE = re.compile(r"\b[A-Z]\w*\s*\{\s|\bField\(id=")


#: How much is read of a message: its start holds the kind, and its end the places. Lance repeats the caller's text in
#: between, which can be as long as a request may be, and no other request is served while a pattern runs over it.
_READ_AT_THE_START = 2_000
_READ_AT_THE_END = 1_000


_NO_WORDS = "Lance refused it, and its reason is not one this door can pass on"


class _Refusal(StrEnum):
    """What the caller did wrong."""

    MISSING_COLUMN = "missing_column"
    #: An expression reads a column that is not there.
    MISSING_IN_EXPRESSION = "missing_in_expression"
    NOT_SUPPORTED = "not_supported"
    INVALID = "invalid"


class _Reading(BaseModel):
    """One error of Lance's, read as the caller's mistake."""

    model_config = ConfigDict(frozen=True)

    refusal: _Refusal
    #: What to tell the caller.
    words: str
    #: The column that is missing, as Lance names it.
    column: str = ""


def shortened(message: str) -> str:
    """`message` without its middle when it is long. Every message of Lance's is cut so before a pattern reads it."""
    if len(message) <= _READ_AT_THE_START + _READ_AT_THE_END:
        return message
    return f"{message[:_READ_AT_THE_START]} … {message[-_READ_AT_THE_END:]}"


def _unescaped(text: str) -> str:
    return re.sub(r"\\(.)", lambda found: {"n": "\n", "t": "\t"}.get(found[1], found[1]), text)


def _text_of(error: str) -> str:
    """The text of `error`, which starts behind its kind, without source locations and without the quoting of the debug form."""
    if (quoted := re.match(r'(?:\w+\()*"((?:[^"\\]|\\.)*)"', error)) is not None:
        error = _unescaped(quoted[1])
    return _RUST_SOURCE_LOCATION.sub("", error).strip()


def _before_an_open_bracket(text: str) -> str:
    opened: list[int] = []
    for at, character in enumerate(text):
        if character in "([":
            opened.append(at)
        elif character in ")]" and opened:
            opened.pop()
    return text[: opened[0]] if opened else text


def _readable(text: str) -> str:
    """`text` without Lance's kinds, source locations and Rust's printed values, or a sentence when nothing is left."""
    text = _BUG_REPORT.sub("", _INNER_KIND.sub("", _RUST_SOURCE_LOCATION.sub("", text)))
    if (value := _RUST_VALUE.search(text)) is not None:
        # The quote that opened before a cut type has lost its end.
        text = re.sub(r"'(\w+)$", r"\1", _before_an_open_bracket(text[: value.start()]))
    text = text.strip().rstrip(":,").strip()
    # One word is the name of a Rust type whose value was cut.
    return text if re.search(r"\s", text) else _NO_WORDS


def clean_lance_message(message: str) -> str:
    """The words of Lance's refusal that a caller may see: no kind, Rust type, source location or address of the table."""
    message = shortened(message)
    error = message[_end_of(_WRAPPERS, message) :]
    return _readable(_text_of(error[_end_of(_KIND, error) :]))


def _end_of(pattern: re.Pattern[str], text: str) -> int:
    found = pattern.match(text)
    return found.end() if found is not None else 0


def _missing_column(text: str) -> _Reading | None:
    """What Lance says of a column that does not exist, with its name as the caller would write it."""
    if (missing := _MISSING_COLUMN.match(text)) is None:
        return None
    if missing["sql"] is not None:
        named = ".".join(part.strip('"') for part in re.findall(r'"(?:[^"]|"")*"|[^".]+', missing["sql"]))
    elif missing["name"] is not None:
        named = ".".join(filter(None, (missing["table"], _unescaped(missing["name"]))))
    else:
        named = missing["path"] or f"{missing['parent']}.{missing['child']}"
    in_expression = missing["sql"] is not None or missing["name"] is not None or missing["in_struct"] is not None
    refusal = _Refusal.MISSING_IN_EXPRESSION if in_expression else _Refusal.MISSING_COLUMN
    return _Reading(refusal=refusal, words=_readable(text), column=named)


def _places(error: str) -> list[str]:
    """The source files at the end of `error`. One in the middle can be text the caller sent."""
    if (found := _PLACES.search(error)) is None:
        return []
    return [place[0] for place in re.finditer(r'/[^\s,:"]+\.rs', found[0])]


def _reads_what_is_stored(place: str, *, stores: bool) -> bool:
    if stores and any(file in place for file in _REFUSES_ROWS):
        return False
    return any(file in place for file in _READS_WHAT_IS_STORED)


def _an_expression_failed(kind: str | None, text: str, places: list[str]) -> bool:
    """Whether an error is the failure of the caller's expression. `text` is what follows its `kind`, as Lance wrote it."""
    match kind:
        case None:
            return _WITHOUT_A_KIND.match(text) is not None
        case "Query Execution error" | "Execution":
            return _EXPRESSION_ERROR.match(text.removeprefix('"')) is not None
        case "Arrow" if _VALUE_ERROR.match(text.removeprefix('"')):
            return True
        case "Arrow" | "IO":
            return _EXPRESSION_OR_FAULT.match(text) is not None and any(file in place for file in _RUNS_EXPRESSIONS for place in places)
        case _:
            return False


def _reason(text: str) -> str:
    """Why an expression failed, in Lance's words."""
    if (unnamed := _WITHOUT_A_KIND.match(text)) is not None:
        return _readable(text[unnamed.end() :].rstrip(" \n~)}"))
    return _readable(text[_end_of(_BEFORE_THE_REASON, text) :])


def _read(message: str, *, stores: bool) -> _Reading | None:
    """What the caller did wrong, when Lance's error says that the caller did, else `None`.

    `stores` says that the operation gives the table rows of a type the caller chose, which Lance may not store.
    """
    message = shortened(message)
    error = message[_end_of(_WRAPPERS, message) :]
    places = _places(error)
    if any(_reads_what_is_stored(place, stores=stores) for place in places):
        return None
    kind = _KIND.match(error)
    name = (kind["display"] or kind["debug"]).removeprefix("LanceError(").rstrip(")") if kind is not None else None
    rest = error[kind.end() :] if kind is not None else error
    text = _text_of(rest)
    # pylance says without a kind that a column is missing.
    if name in (None, "Invalid user input", "InvalidInput", "Index") and (missing := _missing_column(text)) is not None:
        return missing
    match name:
        case "Invalid user input" | "InvalidInput" | "Schema":
            return _Reading(refusal=_Refusal.INVALID, words=_readable(text))
        case None if _NULL_REFUSED.match(text):
            return _Reading(refusal=_Refusal.INVALID, words=_reason(text))
        case None if _NO_GEOMETRY.match(rest):
            return _Reading(refusal=_Refusal.INVALID, words=_NO_GEOMETRY_DETAIL)
        case "Not supported" | "NotSupported":
            words = "Lance runs no aggregate and no window function here" if _NO_AGGREGATE.match(text) else _readable(text)
            return _Reading(refusal=_Refusal.NOT_SUPPORTED, words=words)
        case _ if name is not None and _NO_FIELD_INSIDE.match(text):
            return _Reading(refusal=_Refusal.INVALID, words=_NO_FIELD_INSIDE_DETAIL)
        case _ if _an_expression_failed(name, rest, places):
            return _Reading(refusal=_Refusal.INVALID, words=_reason(text))
        case _:
            return None


def _answer(reading: _Reading, *, action: str) -> LanceNamespaceError:
    """The spec's error for a mistake that is not a column the caller asked for by name."""
    refused = UnsupportedOperationError if reading.refusal is _Refusal.NOT_SUPPORTED else InvalidInputError
    return refused(f"{action}: {reading.words}")


@contextmanager
def caller_sql(action: str) -> Generator[None]:
    """Answer a failure of the caller's own SQL, in an update or a delete, as the caller's mistake.

    Raises:
        InvalidInputError: Lance refused the expression, or a row's value did (400).
        UnsupportedOperationError: Lance does not run the expression, such as an aggregate (406).
    """
    try:
        yield
    except (ValueError, OSError) as exc:
        if (reading := _read(str(exc), stores=False)) is None:
            raise
        log.info("user_sql_rejected", extra={"action": action, "error_type": type(exc).__name__})
        raise _answer(reading, action=action) from exc


#: The columns Lance adds to every read, which no schema holds (pylance 15.0.0).
_ADDED_TO_A_READ = frozenset({"_rowid", "_rowaddr", "_rowoffset", "_row_created_at_version", "_row_last_updated_at_version"})


def _is_a_column(dataset: lance.LanceDataset, path: str) -> bool:
    return path in _ADDED_TO_A_READ or path in dataset.schema.names or dataset.lance_schema.field(path) is not None


@contextmanager
def caller_query(action: str, dataset: lance.LanceDataset, *, columns: Iterable[str] = ()) -> Generator[None]:
    """Answer Lance's refusal of a caller's query as the caller's mistake.

    `columns` are the paths of the columns the query names, outside its expressions. The first that `dataset` lacks is the
    one a refusal names, since Lance names only the first part of a path (pylance 15.0.0).

    Raises:
        TableColumnNotFoundError: The query names a column the table lacks (404).
        InvalidInputError: Lance refused the query for another reason, or a row's value did (400).
        UnsupportedOperationError: Lance does not run what the query asks for (406).
    """
    try:
        yield
    except (InternalError, InvalidInputError, UnsupportedOperationError, RuntimeError, ValueError, OSError) as exc:
        message = str(exc)
        reading = _read(message, stores=False)
        if reading is None:
            if isinstance(exc, InvalidInputError) and message.startswith(_NATIVE_REFUSAL):
                raise InvalidInputError(f"{action}: {clean_lance_message(message)}") from exc
            raise
        log.info("caller_query_rejected", extra={"action": action, "error_type": type(exc).__name__})
        if not reading.column:
            raise _answer(reading, action=action) from exc
        absent = next((path for path in columns if not _is_a_column(dataset, path)), None)
        if absent is None and _is_a_column(dataset, reading.column):
            raise TableColumnNotFoundError(f"{action}: an expression reads a field that column {reading.column!r} does not have") from exc
        raise TableColumnNotFoundError(f"{action}: the table has no column {absent or reading.column!r}") from exc


def refuses_the_query(exc: Exception) -> bool:
    """Whether Lance's text in `exc`, raised by an operation that runs a query, says that the query is at fault."""
    return _read(str(exc), stores=False) is not None


#: How the message of a refusal starts that the native query door raises itself.
_NATIVE_REFUSAL = "Invalid input: "


#: Lance's refusal of rows whose schema is not the table's.
_WRITE_SCHEMA_MARKER = "append with different schema:"


#: Lance giving up on a write that kept losing to others (pylance 13). Nothing was committed.
_WRITE_GAVE_UP_MARKER = "too many concurrent writers"


def _another_commit_is_in_the_way(exc: Exception) -> bool:
    """Whether Lance did not commit the write because a commit landed that it cannot rebase the write over."""
    verdict = classify_commit_failure(exc)
    return verdict is CommitVerdict.INCOMPATIBLE or (verdict is CommitVerdict.RETRYABLE_CONFLICT and is_retryable_conflict(exc))


@contextmanager
def write_schema_errors() -> Generator[None]:
    """Give an in-process write the errors the native backend answers for the same failures.

    Raises:
        TableSchemaValidationError: The rows do not match the table's schema (400).
        InvalidInputError: Lance does not store the rows as they are, for a column's name or its type (400).
        ConcurrentModificationError: The table was too busy, or a commit landed that Lance cannot rebase the write over.
            Nothing was written, so the write may be sent again (409).
    """
    try:
        yield
    except OSError as exc:
        message = str(exc).lower()
        if _another_commit_is_in_the_way(exc):
            raise ConcurrentModificationError(f"{clean_lance_message(str(exc))} Nothing was written, so send the write again") from exc
        if _WRITE_GAVE_UP_MARKER in message:
            raise ConcurrentModificationError(
                "the table took too many concurrent writes for this one to commit; nothing was written, so send the write again"
            ) from exc
        if _WRITE_SCHEMA_MARKER in message:
            raise TableSchemaValidationError(clean_lance_message(str(exc))) from exc
        if (reading := _read(str(exc), stores=True)) is None:
            raise
        # Lance calls a type it does not store unsupported, or invalid input. To the caller both are rows to change.
        raise InvalidInputError(f"Lance does not store these rows: {reading.words}") from exc


#: Mistakes of the caller that Lance reports without the kind of one. The last is a re-type to a timestamp whose zone does
#: not exist: which zones exist is Lance's to say.
_COLUMN_BAD_REQUEST = re.compile(r"(?:LanceError\(Arrow\): )?(?:cannot drop all columns|parser error: invalid timezone)", re.IGNORECASE)


#: Lance's file reader when `add_columns` reads a blob column for an expression. A query and an update read blobs another way
#: (pylance 15.0.0).
_READS_A_BLOB = "Invalid user input: there were more fields in the schema than provided column indices"


def lost_to_other_writers(exc: Exception) -> bool:
    """Whether `write_schema_errors` answers `exc` as a write that other commits kept from landing (409)."""
    return _another_commit_is_in_the_way(exc) or _WRITE_GAVE_UP_MARKER in str(exc).lower()


def refuses_the_write(exc: Exception) -> bool:
    """Whether the write doors answer `exc`, raised as Lance wrote a table's data, with a 4xx."""
    if not isinstance(exc, (ValueError, OSError)):
        return False
    message = str(exc)
    return (
        lost_to_other_writers(exc)
        or _WRITE_SCHEMA_MARKER in message.lower()
        or _COLUMN_BAD_REQUEST.match(message) is not None
        or message.startswith(_READS_A_BLOB)
        or _read(message, stores=True) is not None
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
        UnsupportedOperationError: Lance does not run an expression, such as an aggregate (406).
    """
    try:
        yield
    except LanceNamespaceError:
        raise
    except (ValueError, OSError) as exc:
        message = str(exc)
        detail = clean_lance_message(message)
        if _COLUMN_BAD_REQUEST.match(message) is not None:
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            raise InvalidInputError(f"{action}: {detail}") from exc
        if message.startswith(_READS_A_BLOB):
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            raise UnsupportedOperationError(
                f"{action}: Lance cannot read a blob column to compute a new one; a query can, so read the values with one and write them with your own client"
            ) from exc
        # Before the conflict check below, which looks for words such as `concurrent`, that may be a column's name.
        if (reading := _read(message, stores=False)) is not None:
            log.info("column_op_rejected", extra={"action": action, "error_type": type(exc).__name__})
            if reading.refusal is not _Refusal.MISSING_COLUMN:
                raise _answer(reading, action=action) from exc
            listed = "" if _LISTS_FIELDS.search(detail) or not fields else f". Valid fields are {', '.join(fields)}"
            raise TableColumnNotFoundError(f"{action}: {detail}{listed}") from exc
        verdict = classify_commit_failure(exc)
        if verdict is CommitVerdict.RETRYABLE_CONFLICT:
            raise ConcurrentModificationError(f"{action}: {detail} — re-read the table version and retry") from exc
        if verdict is CommitVerdict.INCOMPATIBLE:
            raise InvalidInputError(
                f"{action}: {detail} — this is NOT retryable: the table changed underneath it (e.g. a concurrent overwrite). "
                "Re-read the current version and re-plan; do not retry this operation"
            ) from exc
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
