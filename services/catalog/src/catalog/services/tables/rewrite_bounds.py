"""Refuses an update or a merge that would hold more rows in memory than one request may, before it reads them.

What each holds was measured on pylance 15.0.0 over rows of 1 MB.
"""

from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Final

import lance
import pyarrow as pa
from lance_namespace import InvalidInputError, MergeInsertIntoTableRequest

from catalog.core.expression_bounds import Built
from catalog.core.expression_reads import built_row_bytes, copies_at, refuse_a_scan_past_the_budget
from catalog.core.query_bounds import TooManyRowsError
from catalog.core.scan_bounds import PROCESS_BATCH_ROWS, ROWS_READ_AHEAD, path_widths, request_budget_bytes, row_width
from catalog.services.cast_size import bytes_in_rows


__all__ = ["refuse_a_merge_past_the_budget", "refuse_an_update_past_the_budget"]


#: How many times a rewrite holds each row it writes: as read, as joined, and as encoded.
_COPIES_OF_A_ROW: Final = 3

#: How many times a merge holds the rows it was sent, the request's own body included.
_COPIES_OF_A_SENT_ROW: Final = 5

#: The index types that a merge finds its rows through. It reads the whole table beside a zone map or a bloom filter.
_FINDS_ROWS: Final = frozenset({"BTree", "Bitmap"})


def refuse_an_update_past_the_budget(dataset: lance.LanceDataset, rows: int, values: Sequence[Built]) -> None:
    """Refuse an update of `rows` rows of `dataset` that one request cannot hold. It rewrites every column of a row.

    `values` is what its expressions build.

    Raises:
        TooManyRowsError: Fewer rows would fit.
        InvalidInputError: Not even one row fits.
    """
    width = row_width(dataset)
    plain = width.plain + built_row_bytes(dataset, values)

    def held(updated: int) -> int:
        return plain * min(_COPIES_OF_A_ROW * updated, ROWS_READ_AHEAD) + width.blobs * min(updated, PROCESS_BATCH_ROWS)

    row_bytes = plain + width.blobs
    advice = _blob_advice(dataset.schema, width.columns, row_bytes)
    _refuse_past_the_budget(rows, held, asked=f"the update matches {rows} rows of about {row_bytes} bytes", advice=advice)


def refuse_a_merge_past_the_budget(
    dataset: lance.LanceDataset, rows: pa.Table, req: MergeInsertIntoTableRequest, *, update_filter: Built, delete_filter: Built
) -> None:
    """Refuse a merge of `rows` into `dataset` that one request cannot hold.

    A merge that updates rows reads from the table the columns the request leaves out, in whole batches. It reads none
    where an index finds the rows, and every row of the table where it also deletes the rows the request does not have.

    The filters are what `refuse_unbounded_expressions` answered for them. The one on matched rows reads the table's
    columns for those rows alone. The one on the rows to delete holds the columns it names for the whole table.

    Raises:
        TooManyRowsError: Fewer rows would fit.
        InvalidInputError: Not even one row fits, or the filter on the rows to delete reads too much.
    """
    stored = dataset.count_rows()
    refuse_a_scan_past_the_budget(dataset, "when_not_matched_by_source_delete_filt", delete_filter, kept_rows=2 * stored)
    if not rows.num_rows:
        return
    sent_bytes = {name: bytes_in_rows(rows.column(name)) for name in rows.column_names}
    sent = -(-sum(sent_bytes.values()) // rows.num_rows)
    sent_widths = {name: -(-taken // rows.num_rows) for name, taken in sent_bytes.items()}
    left_out = [name for name in dataset.schema.names if name not in rows.column_names]
    updates = req.when_matched_update_all or req.when_matched_update_all_filt is not None
    deletes = req.when_not_matched_by_source_delete or req.when_not_matched_by_source_delete_filt is not None
    reads = bool(left_out) and updates and (deletes or not _finds_rows_through_an_index(dataset, req))
    read = row_width(dataset, left_out if reads else [])
    filtered = _filter_row_bytes(dataset, rows.schema, sent_widths, built=update_filter)

    def held(merged: int) -> int:
        own = (_COPIES_OF_A_SENT_ROW * sent + filtered) * merged
        if deletes:
            return own + (2 * read.plain + read.blobs) * stored
        matched = min(merged, stored)
        return own + read.plain * max(_COPIES_OF_A_ROW * matched, min(ROWS_READ_AHEAD, stored)) + 2 * read.blobs * matched

    asked = f"the merge sends {rows.num_rows} rows of about {sent} bytes"
    if 2 * filtered > sent:
        asked += f", takes about {filtered} bytes a row for `when_matched_update_all_filt`"
    if read.columns:
        asked += f" and reads about {read.plain + read.blobs} bytes a row of the columns it leaves out, {left_out[:5]}"
    advice = " Send every column of the table, and the merge reads none of its rows." if reads else ""
    advice += _blob_advice(dataset.schema, read.columns | sent_widths, read.plain + read.blobs + sent)
    _refuse_past_the_budget(rows.num_rows, held, asked=asked, advice=advice)


def _filter_row_bytes(dataset: lance.LanceDataset, rows: pa.Schema, sent_widths: Mapping[str, int], *, built: Built) -> int:
    """The bytes a filter on matched rows takes for one of them. It names a sent column `source.a` and a stored one `target.a`."""
    sent = {name.casefold(): width for name, width in sent_widths.items()}
    stored: Counter[str] = Counter()
    taken = built.own_bytes
    for path in built.copies:
        side, _, column = path.partition(".")
        if side.casefold() == "source":
            taken += copies_at(built, path, schema=rows, column=column) * sent.get(column.partition(".")[0].casefold(), 0)
        elif side.casefold() == "target":
            stored[column] += copies_at(built, path, schema=dataset.schema, column=column)
    return taken + sum(stored[column] * width for column, width in path_widths(dataset, stored).items())


def _finds_rows_through_an_index(dataset: lance.LanceDataset, req: MergeInsertIntoTableRequest) -> bool:
    if req.use_index is False or not dataset.has_index:
        return False
    return any(index.index_type in _FINDS_ROWS and index.field_names == req.on for index in dataset.describe_indices())


def _blob_advice(schema: pa.Schema, widths: Mapping[str, int], row_bytes: int) -> str:
    """Name the plain binary column that holds most of a row of `row_bytes`, if one does."""
    binary = [field.name for field in schema if field.type in (pa.binary(), pa.large_binary())]
    large = next((name for name in binary if 2 * widths.get(name, 0) > row_bytes), None)
    if large is None:
        return ""
    return f" Column {large!r} holds most of a row; a blob column holds such values better, since a request reads them only for the rows it answers or changes."


def _refuse_past_the_budget(rows: int, held: Callable[[int], int], *, asked: str, advice: str) -> None:
    budget = request_budget_bytes()
    if held(rows) <= budget:
        return
    over = f"{asked}, which takes about {held(rows)} bytes of memory, and one request may take {budget}"
    if not (fits := bisect_right(range(1, rows), budget, key=held)):
        raise InvalidInputError(f"{over}; not one such row fits, so run it on your own compute with vended credentials.{advice}")
    raise TooManyRowsError(
        f"{over}; change at most {fits} rows in one request, or run it on your own compute with vended credentials.{advice}", rows_that_fit=fits
    )
