"""Writes to a table: insert, merge-insert, update, delete, restore and dropping an index.

Each acts on the branch that the request names. A write that ignored the branch would change main and still succeed.
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from heapq import nlargest
from typing import Final, NoReturn, cast

import lance
import pyarrow as pa
import pyarrow.compute as pc
from lance import Transaction
from lance.fragment import write_fragments  # noqa: TID251 — the insert door plans a keyed write uncommitted
from lance_namespace import (
    DeleteFromTableRequest,
    DeleteFromTableResponse,
    DropTableIndexResponse,
    InsertIntoTableRequest,
    InsertIntoTableResponse,
    InvalidInputError,
    MergeInsertIntoTableRequest,
    MergeInsertIntoTableResponse,
    RestoreTableRequest,
    RestoreTableResponse,
    TableIndexNotFoundError,
    UnsupportedOperationError,
    UpdateTableRequest,
    UpdateTableResponse,
)

from catalog.core import blobs, formats, primary_keys, provenance_guard
from catalog.core.expression_bounds import lone_literal_or_column, refuse_unbounded_expressions
from catalog.core.expression_reads import refuse_a_scan_past_the_budget
from catalog.core.lance_refusals import caller_sql, lost_to_other_writers, write_schema_errors
from catalog.core.modes import InsertMode
from catalog.core.namespace import disarm_commit_path_cleanup
from catalog.core.run_context import AUTHOR_PROPERTY, IDEMPOTENCY_ANSWER_PROPERTY, IDEMPOTENCY_KEY_PROPERTY, OPERATION_PROPERTY
from catalog.core.version_retention import recorded_branch
from catalog.core.write_load import rows_take
from catalog.services import commit_attempts, commit_authors, commit_rows, committed_files, table_claims
from catalog.services.cast_size import arrays_in, bytes_after_cast, bytes_in_rows, value_lengths
from catalog.services.commit_attempts import Ending, WrittenBy
from catalog.services.tables.commits import KeyFence, NothingStaged, captured, commit_stamped, writing_data
from catalog.services.tables.rewrite_bounds import refuse_a_merge_past_the_budget, refuse_an_update_past_the_budget
from catalog.services.tables.versions import CommitReadback, identifier_to_commit_to, readback_of
from lakehouse.arrow_ipc import COUNTED_PER_ARRAY, ArrowBodyError, ArrowBodyTooLargeError, decode_arrow_body
from lakehouse.lancekit import auto_cleanup
from lakehouse.storage.options import StorageOptions


__all__ = [
    "SYSTEM_INDICES",
    "delete_from_table",
    "drop_index",
    "insert_into_table",
    "merge_insert_into_table",
    "read_arrow_body",
    "refuse_a_restore_carrying_refused_config",
    "restore",
    "update_table",
]


#: The most levels a JSON value may nest. Lance recurses once per level, and a few thousand levels overflow the stack and
#: end the process (pylance 15.0.0).
MAX_JSON_NESTING: Final = 128
#: What a JSON value counts for each `{`, `[` and `,` in it, beside twice its length: a quarter of the most that Lance's conversion
#: (pylance 15.0.0) or `_decode_json` (CPython 3.15.2) takes for an object, an array and an element or a name, since a write takes
#: about four times what it counts for.
_COUNTED_PER_JSON_MARK: Final = (("{", 420), ("[", 164), (",", 83))
#: The most those come to for each byte of a value, which `[{},{},…]` reaches.
_COUNTED_PER_JSON_BYTE: Final = 170
#: A JSON value has its marks counted when it could count for more than this part of the largest body.
_LONG_JSON_PART: Final = 16
#: Rows that a write holds five times, where it holds others four times at most, count for a quarter more: those of a merge,
#: and JSON texts, which Lance stores at up to three times their length (pylance 15.0.0).
_FIVE_FOR_FOUR: Final = 4
#: What a blob, an array of blobs and an array of a merge count for beside their bytes: a quarter of what Lance takes for one,
#: however little it holds, 360 bytes for a blob and up to 4 KB for an array (pylance 15.0.0).
_COUNTED_PER_BLOB: Final = 90
_COUNTED_PER_BLOB_ARRAY: Final = 512
_COUNTED_PER_MERGED_ARRAY: Final = 1024
#: The most characters of a caller's name, or of a message that may quote one, that a refusal repeats.
_QUOTED_CHARACTERS: Final = 300
#: About how many bytes of JSON texts are held as Python strings at once, and what a short one takes beside its bytes.
_JSON_SLICE_BYTES: Final = 1024 * 1024
_STRING_OVERHEAD: Final = 64


def read_arrow_body(data: bytes, *, max_bytes: int) -> pa.Table:
    """Decode the Arrow IPC stream of a request body, and validate all of it.

    Never give Lance rows that were not read here. Given a bad offset, it stores bytes of this process's memory from
    outside the request (pylance 12.0.0).

    Args:
        data: The body.
        max_bytes: The most bytes it may take once its compressed buffers are inflated and each row holds its own value.

    Raises:
        InvalidInputError: The body is too large, is not a valid stream, names a column twice, or has a JSON value that
            Lance cannot store or that takes too much memory to convert.
        ThrottlingError: Unpacked, the rows would take the writes in flight past their limit.
    """
    unpacked = 0

    def before_decoding(size: int) -> None:
        nonlocal unpacked
        unpacked = size
        rows_take(size)

    try:
        rows = decode_arrow_body(data, max_bytes=max_bytes, before_decoding=before_decoding)
        # Views let every row name one value, and Lance writes it for each.
        written = unpacked + sum(bytes_in_rows(column) - column.nbytes for column in rows.columns) + _counted_for_all_blobs(rows)
        if written > max_bytes:
            raise ArrowBodyTooLargeError(
                f"its rows take {written:,} bytes when each holds its own value and each blob its descriptor, over the {max_bytes:,}-byte limit on a body"
            )
    except ArrowBodyTooLargeError as exc:
        raise InvalidInputError(
            f"the request body is too large once decoded: {exc}; write large payloads directly to object storage with vended credentials"
            " instead of through the catalog"
        ) from exc
    except ArrowBodyError as exc:
        raise InvalidInputError(f"the request body is not a valid Arrow IPC stream: {_beginning(str(exc))}") from exc
    if repeated := sorted(name for name, count in Counter(rows.schema.names).items() if count > 1):
        raise InvalidInputError(f"the rows name a column more than once: {_beginning(', '.join(map(repr, repeated)))}; give each column a name of its own")
    _count_rows(rows, taking=written, max_bytes=max_bytes)
    _refuse_values_that_are_not_json(rows)
    return rows


def _beginning(text: str) -> str:
    """As much as a refusal repeats of a caller's text, which can be as long as the body."""
    return text if len(text) <= _QUOTED_CHARACTERS else f"{text[:_QUOTED_CHARACTERS]}…"


def _counted_for_arrays(column: pa.ChunkedArray, data_type: pa.DataType) -> int:
    """What the arrays of `column` as `data_type` count for beside their values, as a body's own do when it is read."""
    return COUNTED_PER_ARRAY * int(column.num_chunks) * arrays_in(data_type)


def _counted_for_all_blobs(rows: pa.Table) -> int:
    return sum(_counted_for_blobs(field, chunk) for field, column in zip(rows.schema, rows.columns, strict=True) for chunk in column.chunks)


def _counted_for_blobs(field: pa.Field, values: pa.Array) -> int:
    """What the blobs, and the bytes marked to become them, in an array of `field` count for beside their bytes, at any depth."""
    if blobs.is_blob_field(field) or blobs.LEGACY_MARK.encode() in (field.metadata or {}):
        return _COUNTED_PER_BLOB_ARRAY + _COUNTED_PER_BLOB * len(values)
    if isinstance(values, pa.ExtensionArray):
        return _counted_for_blobs(field.with_type(values.storage.type), values.storage)
    children = blobs.nested_fields(field)
    if isinstance(values, pa.StructArray):
        return sum(_counted_for_blobs(child, values.field(index)) for index, child in enumerate(children))
    return sum(_counted_for_blobs(child, cast("pa.ListArray", values).values) for child in children)


def _count_rows(rows: pa.Table, *, taking: int, max_bytes: int, converted_at_once: int = 1) -> None:
    """Count the write for its rows, `taking` bytes, and for what their JSON takes more, stored and while it is converted.

    Raises:
        InvalidInputError: The conversion of one value alone would count for more than `max_bytes`.
        ThrottlingError: The rows would take the writes in flight past their limit.
    """
    texts = 0
    costs: list[int] = []
    for path, first, values in _json_arrays(rows):
        lengths = value_lengths(values.storage).fill_null(0).to_numpy()
        texts += int(lengths.sum())
        long = lengths > max_bytes // _LONG_JSON_PART // _COUNTED_PER_JSON_BYTE
        costs.append(int(lengths[~long].max(initial=0)) * _COUNTED_PER_JSON_BYTE)
        for at in long.nonzero()[0].tolist():
            marks = _json_marks(values.storage.slice(at, 1))
            # Python holds a text with a character past U+FFFF at four bytes a character, and twice while it decodes it.
            cost = 2 * int(lengths[at]) + sum(count * each for count, (_, each) in zip(marks, _COUNTED_PER_JSON_MARK, strict=True))
            if cost > max_bytes:
                objects, arrays, commas = marks
                raise InvalidInputError(
                    f"column {_beginning(path)!r} holds a JSON value at position {first + at} that takes too much memory to convert: {lengths[at]:,} bytes with"
                    f" up to {objects:,} objects, {arrays:,} arrays and {commas:,} commas between elements; split it over rows, keep it as text, or write"
                    " it directly to object storage with vended credentials"
                )
            costs.append(cost)
    rows_take(taking + texts // _FIVE_FOR_FOUR + sum(nlargest(converted_at_once, costs)))


def _json_marks(text: pa.Array) -> list[int]:
    """Count each of `_COUNTED_PER_JSON_MARK` in an array of one text. Those inside its strings count too, so none is missed."""
    # `count_substring` takes no view (pyarrow 26.0.1).
    plain = text.cast(pa.large_string()) if pa.types.is_string_view(text.type) else text
    return [pc.call_function("count_substring", [plain], pc.MatchSubstringOptions(mark))[0].as_py() for mark, _ in _COUNTED_PER_JSON_MARK]


def _refuse_values_that_are_not_json(rows: pa.Table) -> None:
    """Raise `InvalidInputError` for a JSON value that Lance could not store. It would fail with a plain `OSError`."""
    for path, first, values in _json_arrays(rows):
        _require_json(path, values, first=first)


def _json_arrays(rows: pa.Table) -> Iterator[tuple[str, int, pa.ExtensionArray]]:
    """Yield every JSON array of the rows with its path and the position of its first value.

    Values below a null struct or list are among them, since Lance encodes them (pylance 13.0.0). Do not combine the
    chunks first: pyarrow cannot do that for an extension column without chunks (25.0.0).
    """
    for field in rows.schema:
        seen: Counter[str] = Counter()
        for chunk in rows.column(field.name).chunks:
            for path, values in _json_values(field.name, chunk):
                yield path, seen[path], values
                seen[path] += len(values)


def _require_json(path: str, values: pa.ExtensionArray, *, first: int) -> None:
    """Check every value of one array, one at a time. `first` is the position of its first value, for the message."""
    texts = values.storage
    if not len(texts):
        return
    longest = int(value_lengths(texts).fill_null(0).to_numpy().max())
    at_once = max(1, _JSON_SLICE_BYTES // (longest + _STRING_OVERHEAD))
    for start in range(0, len(texts), at_once):
        for position, value in enumerate(texts.slice(start, at_once).to_pylist(), start=first + start):
            if value is None:
                continue
            try:
                _decode_json(value)
            except ValueError as exc:
                raise InvalidInputError(f"column {_beginning(path)!r} holds a value that is not JSON at position {position}: {exc}") from exc


def _decode_json(value: str) -> None:
    """Raise `ValueError` for a text that Lance could not store as JSON."""
    # Counting the brackets is cheap, and most values have too few to nest that deep.
    if value.count("[") + value.count("{") > MAX_JSON_NESTING and (depth := _nesting(value)) > MAX_JSON_NESTING:
        raise ValueError(f"it nests {depth} deep, over the {MAX_JSON_NESTING} levels a value may")
    _JSON.decode(value)


def _refuse_computed_json(schema: pa.Schema, updates: dict[str, str]) -> None:
    """Refuse to set a JSON column to a text that only Lance would read.

    Lance parses the text by recursion as it writes the row, and a text computed from a column can hold anything (pylance
    15.0.0).

    Raises:
        InvalidInputError: The expression is not one quoted JSON text, `null` or a column of the same type.
    """
    types = {field.name: field.type for field in schema}
    for path, expression in updates.items():
        # Lance also takes the column's name in backticks (pylance 15.0.0).
        kind = types.get(path.strip("`"))
        if kind is None or not _holds_json(kind):
            continue
        given = lone_literal_or_column(expression)
        if given is not None and given.column is not None and (given.column.lower() == "null" or types.get(given.column) == kind):
            continue
        if given is None or given.text is None or not isinstance(kind, pa.JsonType):
            raise InvalidInputError(
                f"updates computes a value for column {_beginning(path)!r}, which holds JSON; set it to one quoted JSON text, to null or to another JSON "
                "column, or write computed values with merge_insert"
            )
        try:
            _decode_json(given.text)
        except ValueError as exc:
            raise InvalidInputError(f"updates sets column {_beginning(path)!r} to a value that is not JSON: {exc}") from exc


def _holds_json(kind: pa.DataType) -> bool:
    if isinstance(kind, pa.JsonType):
        return True
    return any(_holds_json(kind.field(index).type) for index in range(kind.num_fields))


#: Matches a whole JSON string, so that the brackets in it are skipped, or a single bracket.
_STRING_OR_BRACKET: Final = re.compile(r'"(?:[^"\\]++|\\.?)*+"?|[\[{\]}]', re.DOTALL)


def _nesting(text: str) -> int:
    """Return how deep the arrays and objects of a JSON text nest."""
    depth = deepest = 0
    for found in _STRING_OR_BRACKET.finditer(text):
        if found[0] in ("[", "{"):
            depth += 1
            deepest = max(deepest, depth)
        elif found[0] in ("]", "}"):
            depth -= 1
    return deepest


def _refuse_a_constant(name: str) -> NoReturn:
    """Refuse `NaN`, `Infinity` and `-Infinity`. Python accepts them, and Lance would store null."""
    raise ValueError(f"{name} is no JSON value")


def _named_once(members: list[tuple[str, object]]) -> None:
    """Refuse an object with the same name twice, which Lance cannot encode."""
    if len({name for name, _ in members}) < len(members):
        twice = next(name for name, count in Counter(name for name, _ in members).items() if count > 1)
        raise ValueError(f"an object names {_beginning(twice)!r} twice")


def _drop(_items: list[object]) -> None:
    """Keep nothing of an array: small nested ones, kept, take 49 times their text (CPython 3.15.2)."""


#: Checks a text, and answers none of the objects and arrays in it.
_JSON: Final = json.JSONDecoder(object_pairs_hook=_named_once, array_hook=_drop, parse_constant=_refuse_a_constant)


#: The types whose arrays have their children in `values`. For a map these are structs of a key and a value.
_LIST_LIKE: Final[tuple[Callable[[pa.DataType], bool], ...]] = (
    pa.types.is_list,
    pa.types.is_large_list,
    pa.types.is_fixed_size_list,
    pa.types.is_list_view,
    pa.types.is_large_list_view,
    pa.types.is_map,
)


def _json_values(path: str, values: pa.Array) -> Iterator[tuple[str, pa.ExtensionArray]]:
    """Yield every JSON array in a column with its path, such as `tags[].name`."""
    kind = values.type
    if isinstance(kind, pa.JsonType):
        yield path, cast("pa.ExtensionArray", values)
    elif pa.types.is_struct(kind):
        struct = cast("pa.StructArray", values)
        for index, field in enumerate(kind):
            yield from _json_values(f"{path}.{field.name}", struct.field(index))
    elif any(is_kind(kind) for is_kind in _LIST_LIKE):
        yield from _json_values(f"{path}[]", cast("pa.ListArray", values).values)


def update_table(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: UpdateTableRequest,
    *,
    transaction_properties: dict[str, str],
    judge_copies: Callable[[lance.LanceDataset], None] | None = None,
    fence: KeyFence | None = None,
) -> tuple[UpdateTableResponse, CommitReadback | None]:
    """Set columns of the matching rows to SQL expressions, and return the response with what the commit's event says.

    If no row matches, nothing is committed: the response has `updated_rows` 0 and the version that was read, and the rest
    is `None`.

    `judge_copies` is called with each version planned on, before the rows that match are counted, since a refusal for
    their size tells how large the values are. What it raises refuses the request.

    Raises:
        CommittedUnderKey: An earlier request with the same idempotency key has made this update.
        InvalidInputError: No column is named, one is named twice, an expression or the predicate is invalid, or a JSON
            column is set to a computed text.
        TooManyRowsError: One request cannot hold the rows that match.

    What `commit_stamped` raises passes through.
    """
    named = Counter(path for path, _ in req.updates or [])
    if not named:
        raise InvalidInputError("update requires at least one [path, expression] pair")
    if twice := sorted(path for path, count in named.items() if count > 1):
        raise InvalidInputError(f"update names each column once, but names {_beginning(str(twice))} more than once")
    updates = dict(req.updates)
    where = req.predicate
    condition, *values = refuse_unbounded_expressions([("predicate", where), *(("updates", expression) for expression in updates.values())])

    def set_columns(handle: lance.LanceDataset) -> object:
        _refuse_computed_json(handle.schema, updates)
        return handle.update(updates, where=where)

    def matched(handle: lance.LanceDataset) -> int:
        if judge_copies is not None:
            judge_copies(handle)
        refuse_a_scan_past_the_budget(handle, "predicate", condition)
        rows = int(handle.count_rows(filter=where) if where else handle.count_rows())
        refuse_an_update_past_the_budget(handle, rows, values)
        return rows

    try:
        with caller_sql("invalid update expression or predicate"):
            landed = commit_stamped(
                table,
                so,
                transaction_properties,
                plan=_answering(
                    transaction_properties,
                    captured(table, so, set_columns, branch=req.branch, measure=matched),
                    lambda matched_rows: {"updated_rows": matched_rows or 0},
                ),
                branch=req.branch,
                fence=fence,
            )
    except NothingStaged as unchanged:
        if unchanged.measured != 0:
            raise
        return UpdateTableResponse(updated_rows=0, version=unchanged.version), None
    return UpdateTableResponse(updated_rows=landed.measured or 0, version=landed.version), landed.readback


def delete_from_table(
    table: table_claims.DoorTable, so: StorageOptions, req: DeleteFromTableRequest, *, transaction_properties: dict[str, str], fence: KeyFence | None = None
) -> tuple[DeleteFromTableResponse, CommitReadback]:
    """Delete the matching rows, and return the response with what the commit's event says.

    Raises:
        CommittedUnderKey: An earlier request with the same idempotency key has made this delete.
        InvalidInputError: The predicate is invalid, or one request cannot hold the values it reads.

    What `commit_stamped` raises passes through.
    """
    predicate = req.predicate
    [condition] = refuse_unbounded_expressions([("predicate", predicate)])

    def within_the_budget(handle: lance.LanceDataset) -> None:
        refuse_a_scan_past_the_budget(handle, "predicate", condition)

    with caller_sql("invalid delete predicate"):
        landed = commit_stamped(
            table,
            so,
            _with_answer(transaction_properties, {}),
            plan=captured(table, so, lambda handle: handle.delete(predicate), branch=req.branch, measure=within_the_budget),
            branch=req.branch,
            fence=fence,
        )
    return DeleteFromTableResponse(version=landed.version), landed.readback


def _with_answer(properties: dict[str, str], answer: dict[str, int]) -> dict[str, str]:
    """Add the response to the properties of a write with an idempotency key, so that a repeated request gets the same."""
    if IDEMPOTENCY_KEY_PROPERTY not in properties:
        return properties
    return {**properties, IDEMPOTENCY_ANSWER_PROPERTY: json.dumps(answer, sort_keys=True)}


def _answering[T](
    properties: dict[str, str], plan: Callable[[lance.LanceDataset], tuple[Transaction, T]], answer: Callable[[T], dict[str, int]]
) -> Callable[[lance.LanceDataset], tuple[Transaction, T]]:
    """Do what `_with_answer` does for a write whose response is only known once it is planned."""
    if IDEMPOTENCY_KEY_PROPERTY not in properties:
        return plan

    def answered(dataset: lance.LanceDataset) -> tuple[Transaction, T]:
        transaction, measured = plan(dataset)
        stamped = {**(transaction.transaction_properties or {}), IDEMPOTENCY_ANSWER_PROPERTY: json.dumps(answer(measured), sort_keys=True)}
        return replace(transaction, transaction_properties=stamped), measured

    return answered


def insert_into_table(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: InsertIntoTableRequest,
    *,
    data: bytes,
    max_bytes: int,
    transaction_properties: dict[str, str],
    fence: KeyFence | None = None,
) -> tuple[InsertIntoTableResponse, CommitReadback]:
    """Append rows, or replace all rows, and return the response with what the commit's event says.

    The rows' columns are put in the order of the branch's schema and cast to it. Clients guess types: a browser sends every
    number as `float64`. So `4.0` becomes `4` for an integer column, while `4.5` is refused.

    Lance takes the schema of an overwrite from the rows, with its metadata (pylance 12.0.0). So for an overwrite the
    table's own metadata is put on them, or its lineage and its primary key would be lost, and rows that set reserved keys
    themselves are refused.

    On a table with a primary key, an append is refused if the rows repeat a key or the table already has one of them.

    Args:
        table: The table.
        so: The storage options.
        req: The request, with the mode and the branch.
        data: The rows, as an Arrow IPC stream.
        max_bytes: The limit for `read_arrow_body`.
        transaction_properties: The properties to commit with.
        fence: Finds the commit of an earlier request with the same idempotency key.

    Raises:
        CommittedUnderKey: An earlier request with the same key has made this insert.
        ConcurrentModificationError: The table changed too often meanwhile, and nothing was committed.
        InvalidInputError: The rows are invalid, lack a column of the table or have another one, have a value that does not
            fit its column, set a reserved key, take more than `max_bytes` with the table's types, or repeat a primary key.
        ThrottlingError: The rows would take the writes in flight past their limit.
    """
    # Never pass the caller's mode to pylance unparsed: it also accepts `create`, which the specification does not allow here.
    mode = InsertMode.parse(req.mode)
    sent = read_arrow_body(data, max_bytes=max_bytes)
    if mode is InsertMode.OVERWRITE:
        provenance_guard.refuse_reserved_keys((sent.schema.metadata or {}).keys(), door="insert?mode=overwrite payload")
        formats.refuse_flag_locking_keys((sent.schema.metadata or {}).keys(), door="insert?mode=overwrite payload")
    elif fence is None:
        # Before the table is opened: Lance refuses rows whose types were changed while they waited (pylance 15.0.0).
        table.wait_for_turn(recorded_branch(req.branch))
    transaction_properties = _with_answer(transaction_properties, {"num_inserted_rows": sent.num_rows})
    dataset = disarm_commit_path_cleanup(table.open(so, branch=req.branch), table.segments)
    schema = dataset.schema
    rows = _fitted(sent, schema, mode=mode, max_bytes=max_bytes)
    keys = primary_keys.key_columns(dataset.lance_schema)
    primary_keys.refuse_repeats_within(rows, keys, door="insert")

    def fitted_to(latest: lance.LanceDataset) -> pa.Table:
        return rows if latest.schema.equals(schema, check_metadata=True) else _fitted(sent, latest.schema, mode=mode, max_bytes=max_bytes)

    with write_schema_errors():
        if mode is InsertMode.APPEND and primary_keys.joinable(rows, keys):
            landed = commit_stamped(
                table,
                so,
                transaction_properties,
                plan=lambda latest: primary_keys.plan_new_keys(latest, fitted_to(latest), keys, door="insert"),
                branch=req.branch,
                opened=dataset,
                fence=fence,
            )
            version, readback = landed.version, landed.readback
        elif fence is not None or mode is InsertMode.OVERWRITE:
            # Lance's own insert would rebase after a lost race. That would append the rows of a repeated request twice, and
            # let an overwrite undo a schema change made meanwhile.
            landed = commit_stamped(
                table,
                so,
                transaction_properties,
                plan=lambda latest: (_planned_insert(latest, fitted_to(latest), mode), None),
                branch=req.branch,
                opened=dataset,
                fence=fence,
            )
            version, readback = landed.version, landed.readback
        else:
            version, readback = _append(table, so, dataset=dataset, rows=rows, branch=req.branch, transaction_properties=transaction_properties)
    return InsertIntoTableResponse(version=version, num_inserted_rows=sent.num_rows), readback


def _planned_insert(latest: lance.LanceDataset, rows: pa.Table, mode: InsertMode) -> Transaction:
    """Write the data files of an append or an overwrite, and return its transaction uncommitted."""
    planned = write_fragments(rows, latest, mode=mode.value, return_transaction=True)
    if not isinstance(planned, Transaction):
        raise TypeError(f"write_fragments planned a {type(planned).__name__}, not a Transaction")
    return planned


def _append(
    table: table_claims.DoorTable,
    so: StorageOptions,
    *,
    dataset: lance.LanceDataset,
    rows: pa.Table,
    branch: str | None,
    transaction_properties: dict[str, str],
) -> tuple[int, CommitReadback]:
    """Append rows with Lance's own insert, which may be rebased over other appends.

    Wait for the branch's turn before `dataset` is opened, and call this right after. Return the version and what its event
    says.
    """
    ref = recorded_branch(branch)
    # An error after the insert would make the caller append the rows again, so the store is asked for this before it.
    identifier = identifier_to_commit_to(table.location, so, table.segments, branch=ref)
    table.file_pending_commit()
    operation = transaction_properties.get(OPERATION_PROPERTY, commit_attempts.OTHER)
    try:
        # Lance commits in the same call and does not tell how often it tried, so all its tries are one attempt here.
        with writing_data(operation, attempt=1):
            dataset.insert(rows, mode=InsertMode.APPEND.value, transaction_properties=transaction_properties)
    except OSError as exc:
        if lost_to_other_writers(exc):
            commit_attempts.record(WrittenBy.CATALOG, operation, Ending.GAVE_UP)
        raise
    commit_attempts.record(WrittenBy.CATALOG, operation, Ending.LANDED)
    version = int(dataset.version)
    transaction = committed_files.record_landed(table.record_committed_files, dataset, table_location=table.location, branch=ref, so=so)
    author = transaction_properties.get(AUTHOR_PROPERTY)
    if author is not None:
        ref_key = commit_rows.ref_key(ref, identifier)
        commit_authors.record_landed(
            lambda transaction_uuid, landed: table.record_author(transaction_uuid, version=landed, ref=ref_key, author=author, manifest=None),
            transaction,
            version=version,
            table_location=table.location,
        )
    transaction_uuid = transaction.uuid if transaction is not None else None
    return version, readback_of(dataset, table.segments, uri=dataset.uri, version=version, transaction_uuid=transaction_uuid, branch_identifier=identifier)


def merge_insert_into_table(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: MergeInsertIntoTableRequest,
    *,
    data: bytes,
    max_bytes: int,
    transaction_properties: dict[str, str],
    fence: KeyFence | None = None,
) -> tuple[MergeInsertIntoTableResponse, CommitReadback]:
    """Merge rows into a table on the columns of `req.on`. A row matches where all of them are equal.

    The arguments, and what is returned beside the response, are those of `insert_into_table`.

    Raises:
        CommittedUnderKey: An earlier request with the same idempotency key has made this merge.
        InvalidInputError: The rows, the columns to merge on or a filter are invalid, or the rows repeat a primary key.
        TooManyRowsError: One request cannot hold the merge.

    What `commit_stamped` raises passes through.
    """
    update_filter, delete_filter = refuse_unbounded_expressions(
        [
            ("when_matched_update_all_filt", req.when_matched_update_all_filt),
            ("when_not_matched_by_source_delete_filt", req.when_not_matched_by_source_delete_filt),
        ]
    )
    rows = read_arrow_body(data, max_bytes=max_bytes)
    dataset = disarm_commit_path_cleanup(table.open(so, branch=req.branch), table.segments)
    primary_keys.refuse_repeats_within(rows, primary_keys.key_columns(dataset.lance_schema), door="merge_insert")
    refuse_a_merge_past_the_budget(dataset, rows, req, update_filter=update_filter, delete_filter=delete_filter)
    sent = sum(bytes_in_rows(column) for column in rows.columns)
    # A merge of several record batches converts up to two JSON values at once, a create or an insert one (pylance 15.0.0).
    taking = sent + sent // _FIVE_FOR_FOUR + _COUNTED_PER_MERGED_ARRAY * sum(column.num_chunks for column in rows.columns)
    _count_rows(rows, taking=taking, max_bytes=max_bytes, converted_at_once=2)
    # Build the merge inside `caller_sql`: Lance refuses a column that does not exist already then.
    with write_schema_errors(), caller_sql("invalid merge_insert key, filter or rows"):
        landed = commit_stamped(
            table,
            so,
            transaction_properties,
            plan=_answering(transaction_properties, lambda latest: _merge_builder(latest, req).execute_uncommitted(rows), _merge_counts),
            branch=req.branch,
            opened=dataset,
            fence=fence,
        )
    return MergeInsertIntoTableResponse.model_validate({**_merge_counts(landed.measured), "version": landed.version}), landed.readback


def _merge_counts(stats: object) -> dict[str, int]:
    """Return the row counts from the statistics of a merge."""
    counts = stats if isinstance(stats, dict) else {}
    return {name: int(counts.get(name, 0)) for name in ("num_updated_rows", "num_inserted_rows", "num_deleted_rows")}


def _merge_builder(dataset: lance.LanceDataset, req: MergeInsertIntoTableRequest) -> lance.MergeInsertBuilder:
    """Make the merge that a request describes, as `spec.yaml` defines it.

    A filter counts even if its flag is not set, and unmatched rows are inserted only if the request says so.
    """
    if not req.on:
        raise InvalidInputError("merge_insert needs its key: name at least one field path in on")
    builder = dataset.merge_insert(req.on)
    if req.when_matched_update_all or req.when_matched_update_all_filt is not None:
        builder.when_matched_update_all(req.when_matched_update_all_filt)
    if req.when_not_matched_insert_all:
        builder.when_not_matched_insert_all()
    if req.when_not_matched_by_source_delete or req.when_not_matched_by_source_delete_filt is not None:
        builder.when_not_matched_by_source_delete(req.when_not_matched_by_source_delete_filt)
    if req.use_index is not None:
        builder.use_index(req.use_index)
    return builder


def refuse_a_restore_carrying_refused_config(target: lance.LanceDataset, *, version: int) -> None:
    """Refuse to restore a version whose config has `lance.auto_cleanup.*` or `lance.compaction.*` keys.

    A restore brings that version's config back. With the cleanup keys, Lance would delete old versions in the very
    same commit, even those on hold (pylance 12.0.0). The compaction keys would override the maintenance policy.

    Raises:
        InvalidInputError: The version has such keys.
    """
    config = target.config()
    if armed := auto_cleanup.armed_keys(config):
        raise InvalidInputError(
            f"restore refused: version {version} carries commit-path auto-cleanup config {_beginning(str(armed))}, and restoring it would delete "
            "table versions inside the restore's own commit. Version reclamation belongs to maintenance; restore a version without these keys"
        )
    if steering := formats.compaction_config_keys(config):
        raise InvalidInputError(
            f"restore refused: version {version} carries compaction config {_beginning(str(steering))}, which Lance would plan a compaction from in place "
            "of the table's maintenance policy; restore a version without these keys"
        )


def restore(
    table: table_claims.DoorTable,
    so: StorageOptions,
    req: RestoreTableRequest,
    *,
    transaction_properties: dict[str, str],
) -> tuple[RestoreTableResponse, CommitReadback]:
    """Make an old version of a branch its newest one, and return the response with what the commit's event says.

    Raises:
        InvalidInputError: `refuse_a_restore_carrying_refused_config` refuses the old version's config.
        TableBranchNotFoundError: There is no such branch.
        TableVersionNotFoundError: The branch has no such version.

    What `commit_stamped` raises passes through.
    """
    target = table.open_unchecked(so, version=req.version, branch=req.branch)
    refuse_a_restore_carrying_refused_config(target, version=req.version)
    restored = int(target.version)

    def plan(latest: lance.LanceDataset) -> tuple[Transaction, None]:
        return Transaction(read_version=latest.version, operation=lance.LanceOperation.Restore(restored)), None

    landed = commit_stamped(table, so, transaction_properties, plan=plan, branch=req.branch)
    return RestoreTableResponse(transaction_id=landed.readback.transaction_uuid), landed.readback


#: The indices that Lance keeps for itself (`is_system_index`, pylance 13.0.0).
SYSTEM_INDICES: Final = frozenset({"__lance_frag_reuse", "__lance_mem_wal"})


def drop_index(
    table: table_claims.DoorTable, so: StorageOptions, name: str, *, transaction_properties: dict[str, str]
) -> tuple[DropTableIndexResponse, CommitReadback]:
    """Drop an index from main, and return the response with what the commit's event says.

    Raises:
        TableIndexNotFoundError: The table has no such index.
        UnsupportedOperationError: The index is one of `SYSTEM_INDICES`.

    What `commit_stamped` raises passes through.
    """
    dataset = table.open(so)
    held = {index.name for index in dataset.describe_indices()}
    if name not in held:
        raise TableIndexNotFoundError(f"Table index not found: the table holds no index named {_beginning(name)!r}")
    if name in SYSTEM_INDICES:
        raise UnsupportedOperationError(f"System index '{name}' cannot be dropped via this API")
    landed = commit_stamped(table, so, transaction_properties, plan=captured(table, so, lambda handle: handle.drop_index(name), branch=None), opened=dataset)
    return DropTableIndexResponse(transaction_id=landed.readback.transaction_uuid), landed.readback


def _fitted(sent: pa.Table, target: pa.Schema, *, mode: InsertMode, max_bytes: int) -> pa.Table:
    """The rows of an insert with the columns of `target`, counted and checked again where the cast changed them.

    Raises:
        InvalidInputError: The rows do not fit `target`, take more than `max_bytes` with its types, or have a text that is
            not JSON for a JSON column.
        ThrottlingError: The rows would take the writes in flight past their limit.
    """
    rows = _aligned(sent, target, mode=mode, max_bytes=max_bytes)
    if rows is not sent:
        taking = sum(bytes_in_rows(column) + _counted_for_arrays(column, column.type) for column in rows.columns) + _counted_for_all_blobs(rows)
        _count_under_the_cap(taking, max_bytes)
        _count_rows(rows, taking=taking, max_bytes=max_bytes)
        _refuse_values_that_are_not_json(rows)
    return rows


def _aligned(incoming: pa.Table, target: pa.Schema, *, mode: InsertMode, max_bytes: int) -> pa.Table:
    """Put the columns in the order of `target` and cast them. The same object is returned if nothing has to change."""
    overwrite = mode is InsertMode.OVERWRITE
    if [(f.name, f.type, f.nullable) for f in incoming.schema] == [(f.name, f.type, f.nullable) for f in target]:
        if not overwrite or incoming.schema.equals(target, check_metadata=True):
            return incoming
        return pa.Table.from_arrays(incoming.columns, schema=target)
    present = set(incoming.column_names)
    missing = [f.name for f in target if f.name not in present]
    if missing:
        raise InvalidInputError(f"insert rows are missing column(s): {_beginning(', '.join(missing))}")
    # Do not just drop them: the caller would believe that they were stored.
    unexpected = sorted(present - {f.name for f in target})
    if unexpected:
        raise InvalidInputError(f"insert rows carry column(s) the table does not have: {_beginning(', '.join(unexpected))}")
    selected = pa.table({f.name: _with_blobs(incoming.column(f.name), incoming.schema.field(f.name), f) for f in target})
    # Before the cast: a small dictionary column can grow far beyond the limit in it, and a null becomes an array for each
    # field of a struct.
    columns = [(selected.column(f.name), f.type) for f in target]
    _count_under_the_cap(sum(bytes_after_cast(column, cast_to) + _counted_for_arrays(column, cast_to) for column, cast_to in columns), max_bytes)
    try:
        rows = selected.cast(target if overwrite else pa.schema([pa.field(f.name, f.type, f.nullable) for f in target]))
        # A cast from an integer to a time or a date does not look at its range (pyarrow 26.0.1).
        rows.validate(full=True)
        return rows
    except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError) as exc:
        raise InvalidInputError(f"insert rows don't match the table schema: {_beginning(str(exc))}") from exc


def _with_blobs(column: pa.ChunkedArray, sent: pa.Field, target: pa.Field) -> pa.ChunkedArray:
    """`column` with the bytes marked `lance-encoding:blob` made blobs where `target` has them, in structs too.

    pyarrow cannot cast bytes to a blob. Lance makes blobs of marked bytes itself, whatever the mark's value (pylance
    15.0.0), but a body is cast before Lance has it. Unmarked bytes are left for the cast to refuse, as Lance refuses them.
    """
    made = [_made_blobs(chunk, sent, target) for chunk in column.chunks]
    return pa.chunked_array(made, type=made[0].type) if made else column


def _made_blobs(values: pa.Array, sent: pa.Field, target: pa.Field) -> pa.Array:
    if pa.types.is_struct(sent.type) and pa.types.is_struct(target.type) and blobs.holds_blob(target):
        struct = cast("pa.StructArray", values)
        held = {field.name: field for field in target.type}
        children = [_made_blobs(struct.field(i), field, held.get(field.name, field)) for i, field in enumerate(sent.type)]
        fields = [field.with_type(child.type) for field, child in zip(sent.type, children, strict=True)]
        return pa.StructArray.from_arrays(children, fields=fields, mask=values.is_null())
    is_bytes = pa.types.is_binary(sent.type) or pa.types.is_large_binary(sent.type) or pa.types.is_binary_view(sent.type)
    if not is_bytes or blobs.LEGACY_MARK.encode() not in (sent.metadata or {}) or not blobs.is_blob_field(target):
        return values
    storage = target.type.storage_type
    stored = [values.cast(field.type) if field.name == "data" else pa.nulls(len(values), field.type) for field in storage]
    return pa.ExtensionArray.from_storage(target.type, pa.StructArray.from_arrays(stored, fields=list(storage), mask=values.is_null()))


def _count_under_the_cap(size: int, max_bytes: int) -> None:
    """Refuse rows that take more than one body may as the table's types, and count the others for what they take."""
    if size > max_bytes:
        raise InvalidInputError(
            f"the insert rows take {size:,} bytes as the table's column types, over the {max_bytes:,}-byte limit on a body;"
            " send them as those types, or in smaller inserts"
        )
    rows_take(size)
