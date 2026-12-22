"""Refuses a caller's SQL expression or query that could exhaust the process, before Lance sees it."""

import re
from typing import Final

import lance
import pyarrow as pa
from lance_namespace import InvalidInputError
from lance_namespace_urllib3_client.models import QueryTableRequestColumns

from catalog.core.lance_refusals import caller_sql
from lakehouse.problems.ns_errors import ProblemExtensions


__all__ = [
    "MAX_CALLER_SQL_NESTING",
    "MAX_CALLER_SQL_OPERATORS",
    "TooManyRowsError",
    "refuse_an_unbounded_expression",
    "refuse_an_unbounded_result",
]


class TooManyRowsError(ProblemExtensions, InvalidInputError):
    """A query for more rows than one answer may hold. The problem body gives the most that fit as `rows_that_fit`."""

    def __init__(self, message: str, *, rows_that_fit: int) -> None:
        super().__init__(message)
        self.extensions = {"rows_that_fit": rows_that_fit}


#: The most operators and casts in one expression. Lance plans a chain by recursing once per operator with no limit, and
#: the process ends with SIGSEGV: on pylance 15, at 353 chained `IS TRUE` and at 487 `LIKE` or `::` casts. An `IN (...)`
#: list of any length counts as one operator.
MAX_CALLER_SQL_OPERATORS: Final = 128


#: A string literal or a quoted identifier. One with a doubled quote inside matches as two.
_QUOTED_SQL = re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`")


#: The start of a comment or a dollar-quoted string. A quote inside either would hide the operators after it.
_UNCOUNTABLE_SQL = re.compile(r"--|/\*|\$")


#: The sign of a number in a list, which is no operator.
_SIGNED_ITEM = re.compile(r"(?<=[(,])\s*[-+](?=[\d.])")


#: A run of symbols, an operator keyword or a cast function.
_OPERATOR = re.compile(
    r"[^\w\s(),.;\]]+"
    r"|\b(?:is(?:\s+not)?|(?:not\s+)?(?:in|between|like|ilike|rlike|regexp|similar|match)|not|and|or|xor|isnull|notnull|member|overlaps|operator|div|at|collate"
    r"|cast|try_cast|safe_cast)\b",
    re.IGNORECASE,
)


#: The most calls, casts and `NOT (...)` an expression may nest. Lance's parser tries each twice when the text does not
#: parse, so the cost multiplies per level: on pylance 15, `+ try_cast(not ` takes 0.1 s at 8 levels and over 10 s at 12.
MAX_CALLER_SQL_NESTING: Final = 8


#: What opens or closes a level. The words are those the parser also tries twice, without a bracket.
_LEVEL = re.compile(r"[()\[\]]|\b(?:case|interval|lambda)\b|[^\w\s(),\]] ?not\b", re.IGNORECASE)


#: The text before a bracket that only groups, and so opens no level.
_GROUPS = re.compile(r"(?:^|[^\w ]|\b(?:and|or|in)) ?$", re.IGNORECASE)


_NEGATES = re.compile(r" ?not\b", re.IGNORECASE)


def _nesting(structure: str) -> int:
    """How deep `structure` nests calls and negations."""
    text = re.sub(r"\s+", " ", structure)
    opened: list[int] = []
    depth = deepest = 0
    for level in _LEVEL.finditer(text):
        match level.group():
            case "(" | "[":
                groups = _GROUPS.search(text[max(0, level.start() - 5) : level.start()]) and not _NEGATES.match(text, level.end())
                opened.append(0 if groups else 1)
                depth += opened[-1]
            case ")" | "]":
                depth -= opened.pop() if opened else 0
            case _:
                depth += 1
        deepest = max(deepest, depth)
    return deepest


def refuse_an_unbounded_expression(sql: str | None, *, field: str) -> None:
    """Refuse an expression too long or too deep for Lance to plan safely. Text inside quotes does not count.

    Raises:
        TypeError: `sql` is not a string.
        InvalidInputError: `sql` holds more than `MAX_CALLER_SQL_OPERATORS` operators, nests deeper than
            `MAX_CALLER_SQL_NESTING`, or holds a comment or a dollar-quoted string.
    """
    if sql is None:
        return
    if not isinstance(sql, str):
        raise TypeError(f"{field} must be a SQL string, got {type(sql).__name__}")
    structure = _SIGNED_ITEM.sub(" ", _QUOTED_SQL.sub(" ", sql))
    if _UNCOUNTABLE_SQL.search(structure):
        raise InvalidInputError(f"{field} holds a comment or a $ outside quotes, which is not accepted in an expression")
    operators = len(_OPERATOR.findall(structure))
    if operators > MAX_CALLER_SQL_OPERATORS:
        raise InvalidInputError(
            f"{field} holds {operators} operators and casts; at most {MAX_CALLER_SQL_OPERATORS} are accepted: pass a large set of values as one IN (...) list"
        )
    nesting = _nesting(structure)
    if nesting > MAX_CALLER_SQL_NESTING:
        raise InvalidInputError(f"{field} nests calls {nesting} deep; at most {MAX_CALLER_SQL_NESTING} levels are accepted")


#: Lance takes `k` and `offset` as u32 and raises `OverflowError` past it.
_U32_MAX: Final = 2**32 - 1


#: The rows read to estimate the width of variable-width columns.
_WIDTH_SAMPLE_ROWS: Final = 16


#: What a query answers beside the projection: `_distance` or `_score` (float32) and `_rowid` (u64).
_ANSWER_EXTRA_BYTES: Final = 16


def refuse_an_unbounded_result(dataset: lance.LanceDataset, *, k: int, offset: int | None, columns: QueryTableRequestColumns | None, max_bytes: int) -> None:
    """Refuse a query whose answer could exceed `max_bytes`, before a row is read.

    Lance builds the whole answer in memory before the first byte is sent, and `k=0` asks for every row. The bound on `k`
    comes from the width of a projected row, an estimate where a column has a variable width. `offset` is not bounded by
    size: Lance does not hold the rows it skips.

    Raises:
        TooManyRowsError: `k` rows exceed `max_bytes`.
        InvalidInputError: `k` is 0, or `k` or `offset` exceeds u32.
    """
    skip = offset or 0
    if k == 0:
        raise InvalidInputError("k must be at least 1: k=0 asks for every row in one answer; read a whole table through /changes or a credential vend")
    for name, value in (("k", k), ("offset", skip)):
        if value > _U32_MAX:
            raise InvalidInputError(f"{name}={value} exceeds {_U32_MAX}, the largest row count a query can carry")
    row_bytes = _projected_row_bytes(dataset, columns)
    ceiling = max(1, max_bytes // row_bytes)
    if k > ceiling:
        raise TooManyRowsError(
            f"k = {k} rows of about {row_bytes} bytes exceed this door's {max_bytes}-byte answer (at most {ceiling} rows); "
            "page with a smaller k and an offset, or read a whole table through /changes or a credential vend",
            rows_that_fit=ceiling,
        )


def _projected_row_bytes(dataset: lance.LanceDataset, columns: QueryTableRequestColumns | None) -> int:
    """The bytes one answered row takes in memory, sampled from the table for variable-width columns."""
    projection = (columns.column_names or columns.column_aliases or None) if columns is not None else None
    with caller_sql("invalid query columns"):
        schema = dataset.scanner(columns=projection, limit=1).projected_schema
        widths = [_fixed_width(field.type) for field in schema]
        variable = [i for i, width in enumerate(widths) if width is None]
        sampled = 0
        if variable:
            sample = dataset.scanner(columns=_narrowed(projection, schema, variable), limit=_WIDTH_SAMPLE_ROWS).to_table()
            sampled = -(-int(sample.nbytes) // int(sample.num_rows)) if sample.num_rows else 0
    return sum(width for width in widths if width is not None) + sampled + _ANSWER_EXTRA_BYTES


def _narrowed(projection: list[str] | dict[str, str] | None, schema: pa.Schema, positions: list[int]) -> list[str] | dict[str, str]:
    """`projection` cut down to the columns at `positions` of `schema`, which lists its fields in the projection's order."""
    if isinstance(projection, dict):
        items = list(projection.items())
        return dict(items[i] for i in positions)
    if projection:
        return [projection[i] for i in positions]
    return [schema.field(i).name for i in positions]


def _fixed_width(data_type: pa.DataType) -> int | None:
    """The bytes one value of `data_type` takes in memory, or `None` when that depends on the value."""
    if pa.types.is_fixed_size_list(data_type):
        inner = _fixed_width(data_type.value_type)
        return None if inner is None else inner * int(data_type.list_size)
    if pa.types.is_struct(data_type):
        widths = [_fixed_width(data_type.field(i).type) for i in range(data_type.num_fields)]
        return None if None in widths else sum(w for w in widths if w is not None)
    try:
        return max(1, int(data_type.bit_width) // 8)
    except ValueError:
        return None
