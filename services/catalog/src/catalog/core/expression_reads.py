"""Refuses an expression over a table's large values that would hold more memory than one request may, before Lance reads them."""

from collections.abc import Mapping, Sequence
from typing import Final

import lance
import pyarrow as pa
from lance_namespace import InvalidInputError

from catalog.core.expression_bounds import Built
from catalog.core.scan_bounds import PROCESS_BATCH_ROWS, ROWS_READ_AHEAD, holds_a_text, path_widths, request_budget_bytes, rows_a_batch


__all__ = ["built_row_bytes", "copies_at", "refuse_a_scan_past_the_budget", "rows_a_batch_building"]


#: How many batches of what an expression builds are taken to be held at once. At one row a batch, expressions that build 2
#: to 34 MiB a row held at most 108 MiB on pylance 15.0.0, and the largest of them three rows.
_BATCHES_READ_AHEAD: Final = ROWS_READ_AHEAD // PROCESS_BATCH_ROWS


def built_row_bytes(source: lance.LanceDataset | lance.LanceFragment, expressions: Sequence[Built]) -> int:
    """The bytes the expressions take together for one row of `source`: what they read and what they build."""
    widths = path_widths(source, {path for built in expressions for path in built.copies})
    return sum(_row_bytes(built, source.schema, widths) for built in expressions)


def copies_at(built: Built, path: str, *, schema: pa.Schema, column: str) -> int:
    """How many times an expression builds the value it names `path`, which is `column` in a table of `schema`."""
    return (built.text_copies if holds_a_text(schema, column) else built.copies)[path]


def rows_a_batch_building(source: lance.LanceDataset | lance.LanceFragment, field: str, expressions: Sequence[Built], *, read_bytes: int = 0) -> int:
    """How many rows a scan of `source` that evaluates a caller's expressions reads at a time.

    It bounds what the expressions build. Of a stored column of large values Lance reads more rows ahead, whatever the batch
    (pylance 15.0.0).

    Args:
        source: What is scanned.
        field: The request's field that holds the expressions, which the refusal names.
        expressions: What each expression builds, from `refuse_unbounded_expressions`.
        read_bytes: The bytes a row the scan reads beside them.

    Raises:
        InvalidInputError: One request cannot hold the batches Lance reads ahead, even at one row each.
    """
    row_bytes = built_row_bytes(source, expressions) + read_bytes
    held = _BATCHES_READ_AHEAD * row_bytes
    if held > (budget := request_budget_bytes()):
        raise InvalidInputError(
            f"{field} takes about {row_bytes} bytes for each row. Lance holds {_BATCHES_READ_AHEAD} rows at once, about {held} bytes of memory, "
            f"and one request may take {budget}. Build less of a large column, or run it on your own compute with vended credentials."
        )
    return rows_a_batch(row_bytes)


def _row_bytes(built: Built, schema: pa.Schema, widths: Mapping[str, int]) -> int:
    return built.own_bytes + sum(copies_at(built, path, schema=schema, column=path) * widths[path] for path in built.copies if path in widths)


def refuse_a_scan_past_the_budget(dataset: lance.LanceDataset, field: str, built: Built, *, rows: int = ROWS_READ_AHEAD, kept_rows: int = 0) -> None:
    """Refuse an expression that Lance evaluates over `dataset` in batches of its own size, when one request cannot hold them.

    Args:
        dataset: The version that is read.
        field: The request's field that holds the expression, which the refusal names.
        built: What the expression builds, from `refuse_unbounded_expressions`.
        rows: How many rows the operation evaluates it over, where that is fewer than Lance reads ahead.
        kept_rows: How many rows of the columns it names the operation holds until it ends.

    Raises:
        InvalidInputError: The batches exceed what one request may take.
    """
    widths = path_widths(dataset, built.copies)
    if not widths:
        return
    batches = min(rows, ROWS_READ_AHEAD, dataset.count_rows())
    held = batches * _row_bytes(built, dataset.schema, widths) + kept_rows * sum(widths.values())
    if held <= (budget := request_budget_bytes()):
        return
    widest = max(widths, key=lambda path: widths[path])
    raise InvalidInputError(
        f"{field} reads column {widest!r}, about {widths[widest]} bytes a row, which takes about {held} bytes of memory at once, "
        f"and one request may take {budget}. Run it on your own compute with vended credentials. "
        "A blob column holds large binary values better, since a condition on it reads none of their bytes."
    )
