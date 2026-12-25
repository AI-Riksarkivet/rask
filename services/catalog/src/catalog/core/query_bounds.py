"""Refuses a query whose answer, or a commit whose rows, could exhaust the process."""

from typing import Final

import lance
import pyarrow as pa
from lance_namespace import AnalyzeTableQueryPlanRequest, InvalidInputError, QueryTableRequest
from lance_namespace_urllib3_client.models import QueryTableRequestColumns

from catalog.core.lance_refusals import caller_query
from catalog.core.scan_bounds import columns_named_in, request_budget_bytes, row_width
from lakehouse.problems.ns_errors import ProblemExtensions


__all__ = [
    "DEFAULT_VECTOR_COLUMN",
    "TooManyRowsError",
    "find_the_skipped_rows_too",
    "refuse_an_unbounded_result",
    "refuse_rows_past_the_budget",
]


class TooManyRowsError(ProblemExtensions, InvalidInputError):
    """A request over more rows than one may hold. The problem body gives the most that fit as `rows_that_fit`."""

    def __init__(self, message: str, *, rows_that_fit: int) -> None:
        super().__init__(message)
        self.extensions = {"rows_that_fit": rows_that_fit}


def refuse_rows_past_the_budget(rows: int, row_bytes: int, *, asked: str) -> None:
    """Refuse a commit of `rows` rows when judging it holds `row_bytes` for each and that is more than one request may take.

    `asked` begins the refusal and says what the commit does.

    Raises:
        TooManyRowsError: Fewer rows would fit.
    """
    if rows > (fits := request_budget_bytes() // row_bytes):
        raise TooManyRowsError(f"{asked}, and one commit is judged over at most {fits:,} rows here; commit at most {fits:,} rows at a time", rows_that_fit=fits)


#: Lance takes `k` and `offset` as u32 and raises `OverflowError` past it.
_U32_MAX: Final = 2**32 - 1


#: The columns only a search has. A scan of the table, which the width of a row is read with, refuses them.
_ADDED_BY_A_SEARCH: Final = ("_distance", "_score")


#: What a query answers beside the projection: `_distance` or `_score` (float32) and `_rowid` (u64).
_ANSWER_EXTRA_BYTES: Final = 16


#: The column Lance searches when a query names none (pylance 15.0.0).
DEFAULT_VECTOR_COLUMN: Final = "vector"


def refuse_an_unbounded_result(dataset: lance.LanceDataset, query: QueryTableRequest | AnalyzeTableQueryPlanRequest, *, max_bytes: int) -> None:
    """Refuse a query that could read more than `max_bytes` of rows, before a row is read.

    Lance builds the whole answer in memory before the first byte is sent, and `k=0` asks for every row. The bound comes
    from the width of a projected row, an estimate where a column has a variable width. A search by one vector finds the
    rows it skips too, and one by several vectors answers `k` rows for each. The rows any other query skips are not
    counted, since Lance does not hold them.

    Raises:
        TooManyRowsError: The rows exceed `max_bytes`, and a smaller `k` would fit.
        InvalidInputError: `k` is 0, `k` or `offset` exceeds u32, or no `k` fits behind this `offset` or for this many
            vectors.
        TableColumnNotFoundError: The query names a column the table lacks.
    """
    k, skip = query.k, query.offset or 0
    if k == 0:
        raise InvalidInputError("k must be at least 1: k=0 asks for every row in one answer; read a whole table through /changes or a credential vend")
    for name, value in (("k", k), ("offset", skip)):
        if value > _U32_MAX:
            raise InvalidInputError(f"{name}={value} exceeds {_U32_MAX}, the largest row count a query can carry")
    row_bytes = _projected_row_bytes(dataset, query.columns)
    ceiling = max(1, max_bytes // row_bytes)
    searches = _searches(dataset, query)
    found_and_skipped = skip if _searches_by_one_vector(query) else 0
    if (k + found_and_skipped) * searches <= ceiling:
        return
    limit = f"rows of about {row_bytes} bytes exceed this door's {max_bytes}-byte answer (at most {ceiling} rows)"
    fits = ceiling // searches - found_and_skipped
    if fits < 1:
        if searches > 1:
            raise InvalidInputError(f"{searches} query vectors: {limit}; send fewer vectors in one query")
        raise InvalidInputError(f"offset = {skip} of a vector search: {limit}; start the search further out with `lower_bound` in place of an offset")
    asked = f"k = {k}" + (f" behind offset = {skip}" if found_and_skipped else "") + (f" for each of {searches} query vectors" if searches > 1 else "")
    raise TooManyRowsError(
        f"{asked}: {limit}; ask for a smaller k and page with an offset, or read a whole table through /changes or a credential vend",
        rows_that_fit=fits,
    )


def find_the_skipped_rows_too(query: QueryTableRequest | AnalyzeTableQueryPlanRequest) -> None:
    """Make `query`, when it searches by one vector, find `k + offset` rows, so that `k` are left behind the offset.

    Lance finds the `k` nearest rows first and skips `offset` of those (pylance 15.0.0). A search by several vectors is
    left as it is, since Lance refuses an offset there.

    A filter that runs after the search cannot be paged this way. It leaves fewer than the rows found, and Lance skips
    `offset` of those that are left, so every page would lose rows (pylance 15.0.0).

    Raises:
        InvalidInputError: `k + offset` exceeds u32, or the filter runs after the search.
    """
    if not query.offset or not query.k or not _searches_by_one_vector(query):
        return
    if query.filter and not query.prefilter:
        raise InvalidInputError(
            "a vector search with an offset filters the rows it found and then skips some of those left, so its pages would lose rows; "
            "send `prefilter: true`, which filters before the search and pages through every match"
        )
    if (found := query.k + query.offset) > _U32_MAX:
        raise InvalidInputError(f"k + offset = {found} exceeds {_U32_MAX}, the largest row count a query can carry")
    # Lance refuses an `ef` below the candidates it needs, `refine_factor` for each row to find (pylance 15.0.0). One too
    # small for the caller's own `k` is left for it to refuse.
    candidates_per_row = query.refine_factor or 1
    if query.ef is not None and query.ef >= query.k * candidates_per_row:
        query.ef = max(query.ef, found * candidates_per_row)
    query.k = found


def _searches_by_one_vector(query: QueryTableRequest | AnalyzeTableQueryPlanRequest) -> bool:
    return bool(query.vector.single_vector)


def _searches(dataset: lance.LanceDataset, query: QueryTableRequest | AnalyzeTableQueryPlanRequest) -> int:
    """How many searches of `k` rows `query` runs.

    Several vectors are one search each on a column that holds one vector a row, and one search together on a column that
    holds several (pylance 15.0.0).
    """
    vectors = query.vector.multi_vector
    if not vectors:
        return 1
    searched = query.vector_column or DEFAULT_VECTOR_COLUMN
    with caller_query("invalid query", dataset, columns=[searched]):
        column = dataset.scanner(columns=[searched], limit=1).projected_schema.field(0)
    return len(vectors) if pa.types.is_fixed_size_list(column.type) else 1


def _projected_row_bytes(dataset: lance.LanceDataset, columns: QueryTableRequestColumns | None) -> int:
    """The bytes one answered row takes in memory, sampled from the table for variable-width columns."""
    names = (columns.column_names or ()) if columns is not None else ()
    aliases = (columns.column_aliases or {}) if columns is not None else {}
    # Lance reads `*` as every column, under an alias too, and drops the alias (pylance 15.0.0).
    if "*" in names:
        raise InvalidInputError("invalid query columns: '*' is no column's name; send no `columns` to read every column")
    if every := next((alias for alias, sql in aliases.items() if sql == "*"), None):
        raise InvalidInputError(f"invalid query columns: {every!r} stands for '*', which is no expression; send no `columns` to read every column")
    added = [name for name in _ADDED_BY_A_SEARCH if name not in dataset.schema.names]
    with caller_query("invalid query columns", dataset, columns=names):
        if names:
            asked = row_width(dataset, [name for name in names if name not in added])
        elif aliases:
            # An alias over a distance has no value outside the search, so the columns it reads stand for it.
            stand_ins = {alias: columns_named_in(dataset.schema, sql) for alias, sql in aliases.items() if any(name in sql for name in added)}
            asked = row_width(dataset, {alias: sql for alias, sql in aliases.items() if alias not in stand_ins})
            return asked.plain + sum(row_width(dataset, read).plain for read in stand_ins.values()) + _ANSWER_EXTRA_BYTES
        else:
            asked = row_width(dataset)
    return asked.plain + _ANSWER_EXTRA_BYTES
