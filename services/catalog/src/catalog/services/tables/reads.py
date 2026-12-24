"""Reads the catalog answers itself from an open dataset: a row count on a branch, and the change feed of a table."""

import io
import itertools
from collections.abc import Iterator
from typing import Any, Final, override

import lance
import pyarrow as pa
from lance_namespace import CountTableRowsRequest, InvalidInputError, InvalidTableStateError, UnsupportedOperationError
from pydantic import BaseModel

from catalog.core.expression_bounds import refuse_unbounded_expressions
from catalog.core.expression_reads import rows_a_batch_building
from catalog.core.lance_refusals import caller_query, caller_sql, raise_if_store_outage
from catalog.core.scan_bounds import row_width, rows_a_batch
from catalog.core.version_retention import recorded_branch
from catalog.schemas import ChangeKind
from catalog.services import changes, table_claims
from lakehouse.storage.options import StorageOptions


__all__ = [
    "MOST_VERSIONS_IN_A_CHANGE_WINDOW",
    "RowCount",
    "count_rows",
    "read_changes",
    "refuse_a_branch_this_door_cannot_honour",
]


def refuse_a_branch_this_door_cannot_honour(branch: str | None, *, door: str, remedy: str | None = None) -> None:
    """Refuse a branch for an operation that can only act on main.

    The namespace backend accepts `branch` on queries and index builds and ignores it: a query answers main's rows with
    200, and an index is built on main. `main` is Lance's alias for the default branch, so it passes. `remedy` tells the
    caller what to do instead.

    Raises:
        UnsupportedOperationError: `branch` names a branch other than main.
    """
    if recorded_branch(branch) is not None:
        raise UnsupportedOperationError(
            f"{door} cannot be scoped to a branch {branch!r}: the underlying implementation answers from the main branch regardless of "
            f"`branch`, so honouring the parameter here would return main's rows labelled as {branch!r}. "
            + (remedy or "Read the branch through `count_rows`, or query it directly.")
        )


class RowCount(BaseModel):
    """A count and the version it was counted at."""

    count: int
    version: int


def count_rows(table: table_claims.DoorTable, so: StorageOptions, req: CountTableRowsRequest) -> RowCount:
    """Count the rows at the version and branch the request names.

    Counted on the dataset itself, because the namespace backend's `count_table_rows` ignores `branch` and counts main.
    """
    [condition] = refuse_unbounded_expressions([("predicate", req.predicate)])
    dataset = table.open(so, version=req.version, branch=req.branch)
    with caller_query("invalid count predicate", dataset):
        if req.predicate is None:
            counted = dataset.count_rows()
        else:
            counted = dataset.scanner(filter=req.predicate, batch_size=rows_a_batch_building(dataset, "predicate", [condition])).count_rows()
    return RowCount(count=int(counted), version=int(dataset.version))


class _ChunkSink(io.RawIOBase):
    """A write target for the Arrow writer that holds only what was written since the last drain."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    @override
    def writable(self) -> bool:
        return True

    @override
    def write(self, b: Any) -> int:
        payload = bytes(b)
        self._parts.append(payload)
        return len(payload)

    def drain(self) -> bytes:
        """Return and forget what was written since the last call."""
        out = b"".join(self._parts)
        self._parts.clear()
        return out


def _arrow_file_chunks(schema: pa.Schema, first: pa.RecordBatch | None, rest: Iterator[pa.RecordBatch]) -> Iterator[bytes]:
    """Yield one Arrow IPC file, a batch at a time.

    The answer's media type is `application/vnd.apache.arrow.file`, so the framing is the file format, whose footer is
    written when the writer closes. With `first` None the file holds a schema and no rows.
    """
    sink = _ChunkSink()
    batches = rest if first is None else itertools.chain((first,), rest)
    with pa.ipc.new_file(sink, schema) as writer:
        for batch in batches:
            writer.write_batch(batch)
            if chunk := sink.drain():
                yield chunk
    if chunk := sink.drain():
        yield chunk


def read_changes(
    table: table_claims.DoorTable,
    so: StorageOptions,
    *,
    begin_version: int,
    end_version: int | None,
    kind: ChangeKind,
    columns: list[str] | None = None,
    branch: str | None = None,
) -> tuple[int, Iterator[bytes]]:
    """Return the version the window ends at, and the rows changed in `(begin_version, end_version]` as an Arrow file.

    Every row is read from one snapshot, the version the window ends at, so a closed window answers the same rows however
    far the table has moved on. The version columns are always in the answer. `deleted` answers row ids alone.

    The file is yielded a batch at a time because one version can hold the whole table. A batch holds fewer rows where a
    row is wide.

    Raises:
        InvalidInputError: The window is invalid or wider than `MOST_VERSIONS_IN_A_CHANGE_WINDOW`, or Lance rejects the
            projection.
        TableVersionNotFoundError: `end_version` is not a version of the branch.
        InvalidTableStateError: The table has no stable row ids, or a version in the window cannot be followed.
    """
    changes.validate_window(begin_version=begin_version, end_version=end_version)
    label = ".".join(table.segments)
    dataset = table.open(so, version=end_version, branch=branch)
    changes.require_row_versions(stable_row_ids=dataset.has_stable_row_ids, table=label)
    end = int(dataset.version)
    if begin_version > 0 and end - begin_version > MOST_VERSIONS_IN_A_CHANGE_WINDOW:
        raise InvalidInputError(
            f"the change window on table {label} spans {end - begin_version} versions and one request follows at most "
            f"{MOST_VERSIONS_IN_A_CHANGE_WINDOW}: ask with end_version={begin_version + MOST_VERSIONS_IN_A_CHANGE_WINDOW}, then from there"
        )
    spans = _window_spans(dataset, begin_version, end, branch=branch)
    if begin_version > 0:
        _require_followable_window(spans, table=label)
    if kind == "deleted":
        # From version 0 the reader held no rows, so none of its rows were deleted. `delta()` would need version 1's
        # manifest, which cleanup removes.
        return end, (_deleted_row_ids(spans) if begin_version > 0 else _arrow_file_chunks(_DELETED_SCHEMA, None, iter(())))
    predicate = changes.change_filter(begin_version=begin_version, end_version=end, kind=kind)
    projection = changes.feed_projection(columns, data_columns=dataset.schema.names)
    with caller_sql("invalid change-feed predicate"):
        scanner = dataset.scanner(filter=predicate, columns=projection, batch_size=rows_a_batch(row_width(dataset, projection).plain))
        # `to_batches()` is lazy. Pulling the first batch here makes a bad scan a 400; raised later, it would cut off a
        # 200 that is already streaming.
        batches = scanner.to_batches()
        first = next(batches, None)
    return end, _arrow_file_chunks(scanner.projected_schema, first, batches)


#: Most versions one change-feed request may span. Each costs a store read before the answer starts. A window from
#: version 0 reads none and is not bounded.
MOST_VERSIONS_IN_A_CHANGE_WINDOW: Final = 1000


class _WindowSpan(BaseModel):
    """The versions `(low, high]` of a window that one branch committed."""

    model_config = {"arbitrary_types_allowed": True}

    handle: lance.LanceDataset
    #: The branch `handle` is on, `None` for main.
    ref: str | None
    low: int
    high: int


def _window_spans(dataset: lance.LanceDataset, begin: int, end: int, *, branch: str | None) -> list[_WindowSpan]:
    """Split `(begin, end]` by the branch that committed each version, newest first.

    A branch's own writes start above its `parent_version`. That version and those below it are read on the parent: the
    branch holds a `Clone` at the first and none of the others.
    """
    spans: list[_WindowSpan] = []
    handle, high, name = dataset, end, recorded_branch(branch)
    while True:
        if name is None:
            spans.append(_WindowSpan(handle=handle, ref=None, low=begin, high=high))
            break
        listed = handle.branches.list().get(name) or {}
        parent = listed.get("parent_version")
        floor = int(parent) if isinstance(parent, int) else 0
        spans.append(_WindowSpan(handle=handle, ref=name, low=max(begin, floor), high=high))
        if begin >= floor:
            break
        parent_branch = listed.get("parent_branch")
        name = parent_branch if isinstance(parent_branch, str) else None
        handle, high = handle.checkout_version((name, floor)), floor
    return [span for span in spans if span.high > span.low]


def _require_followable_window(spans: list[_WindowSpan], *, table: str) -> None:
    """Refuse a window whose changes the version columns do not describe, or whose history a cleanup removed.

    The version the window begins at must still exist too, since `delta()` reads it for deleted rows.

    Raises:
        InvalidTableStateError: A version of the window cannot be followed or read.
    """
    for span in spans:
        for version in range(span.high, span.low, -1):
            _require_followable_version(span, version, table=table)
    if not spans:
        return
    lowest = spans[-1]
    try:
        lowest.handle.checkout_version((lowest.ref, lowest.low))
    except BaseException as exc:  # a Rust panic is not an Exception
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        raise_if_store_outage(exc, table=table)
        raise InvalidTableStateError(
            f"the change window on table {table} cannot be followed: its begin version {lowest.low} is no longer retained "
            f"({type(exc).__name__}). Resynchronise from begin_version=0."
        ) from exc


def _require_followable_version(span: _WindowSpan, version: int, *, table: str) -> None:
    """Refuse `version` when its transaction cannot be read or the version columns do not describe it."""
    try:
        transaction = span.handle.read_transaction(version)
    except BaseException as exc:  # a Rust panic is not an Exception
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        raise_if_store_outage(exc, table=table)
        raise InvalidTableStateError(
            f"the change window on table {table} cannot be followed: version {version}'s transaction is unreadable "
            f"({type(exc).__name__}). Resynchronise from begin_version=0."
        ) from exc
    if (reason := changes.unfollowable(transaction)) is not None:
        raise InvalidTableStateError(
            f"the change window on table {table} cannot be followed: version {version} {reason}, so the version columns "
            "do not describe what changed. Resynchronise from begin_version=0."
        )


#: The schema of Lance's answer for deleted rows.
_DELETED_SCHEMA: Final = pa.schema([pa.field("_rowid", pa.uint64())])


def _deleted_row_ids(spans: list[_WindowSpan]) -> Iterator[bytes]:
    """Yield the `_rowid`s deleted in `spans` as an Arrow file.

    One `delta()` per span: on a branch it refuses a begin below the branch point.
    """
    with caller_sql("invalid deleted-row window"):
        readers = [span.handle.delta(begin_version=span.low, end_version=span.high).get_deleted_row_ids() for span in spans]
        batches = (*reader for reader in readers)
        first = next(batches, None)
    return _arrow_file_chunks(readers[0].schema if readers else _DELETED_SCHEMA, first, batches)
