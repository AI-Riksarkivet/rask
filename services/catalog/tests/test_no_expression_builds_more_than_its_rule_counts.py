"""What the rules for a caller's SQL count is held to what the installed Lance builds, for every function it knows.

`pylance_15_functions.txt` holds the names pylance 15.0.0 knows. An upgrade writes the new release's names there and runs
this test; a function that builds more than its rule counts needs a rule of its own.
"""

from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import lance
import pyarrow as pa
import pytest
from lance_namespace import InvalidInputError

from catalog.core.expression_bounds import refuse_unbounded_expressions
from catalog.core.expression_reads import copies_at


_ITEMS = 2_000
_FUNCTIONS = Path(__file__).with_name("pylance_15_functions.txt").read_text(encoding="utf-8").split()
_ITEM_TYPES = ["Boolean", "Int8", "UInt8", "Float16", "Float64", "Int64", "Date32", "Timestamp(Microsecond, None)", "Decimal256(76, 0)"]
_TYPES = [
    *_ITEM_TYPES,
    *("Utf8", "Utf8View", "Binary", "FixedSizeBinary(8)"),
    *(f"List({item})" for item in [*_ITEM_TYPES, "Utf8", "LargeUtf8", "Utf8View", "Binary", "FixedSizeBinary(20)"]),
    *("LargeList(Float64)", f"FixedSizeList({_ITEMS}, Float64)", f"FixedSizeList({_ITEMS} x non-null Utf8)", "FixedSizeList(3, Decimal128(38, 0))"),
    *("Dictionary(Int32, Utf8)", 'Struct("a (b": FixedSizeBinary(500), "c": FixedSizeList(100, Int64))'),
]


def _list(item: object, kind: pa.DataType) -> pa.Array:
    return pa.array([[item] * _ITEMS], pa.list_(kind))


_ROW = {
    "t": pa.array(["a,ŉ" * _ITEMS]),
    "u8": _list(255, pa.uint8()),
    "bools": _list(False, pa.bool_()),
    "f64": _list(-1.2345678901234567e-300, pa.float64()),
    "j": pa.array(['{"a": [' + "1, " * _ITEMS + "1]}"]),
    "id": pa.array([7], pa.int8()),
    "day": pa.array([date(2020, 1, 2)]),
    "b": pa.array([b"\xff" * _ITEMS], pa.large_binary()),
}
_WIDER_ROW = _ROW | {
    "f16": _list(6.0e-8, pa.float16()),
    "f32": _list(1.1754944e-38, pa.float32()),
    "d256": _list(Decimal("-1.5"), pa.decimal256(76, 70)),
    "vector": pa.array([[0.5] * _ITEMS], pa.list_(pa.float32(), _ITEMS)),
    "words": _list("", pa.string()),
    "line": pa.array([f"LINESTRING({'1e-300 1e300,' * 100}1 1)"]),
}


@pytest.fixture(scope="module")
def table(tmp_path_factory: pytest.TempPathFactory) -> lance.LanceDataset:
    return lance.write_dataset(pa.table(_WIDER_ROW), tmp_path_factory.mktemp("built") / "t", data_storage_version="2.2")


def _of_every_function(shape: str) -> Iterator[str]:
    return (shape.format(f=name, c=column) for name in _FUNCTIONS for column in _ROW)


def _of(shape: str, words: list[str]) -> Iterator[str]:
    return (shape.format(w=word, c=column) for word in words for column in _WIDER_ROW)


_JOINS = ["array_to_string", "array_join"]
_LISTS = ["array_append", "array_prepend", "array_concat", "array_union", "array_remove_all", "nvl2", "coalesce", "nullif", "greatest", "make_array"]


@pytest.mark.parametrize(
    "expressions",
    [
        pytest.param(_of_every_function("{f}({c})"), id="one-column"),
        pytest.param(_of_every_function("{f}({c}, 'a')"), id="a-text"),
        pytest.param(_of_every_function("{f}({c}, 1)"), id="a-number"),
        pytest.param(_of_every_function("{f}({c}, 'a', 'bcd')"), id="two-texts"),
        pytest.param(_of_every_function("{f}({c}, {c})"), id="the-column-twice"),
        pytest.param(_of_every_function("{f}({c}, {c}, {c})"), id="the-column-three-times"),
        pytest.param(_of_every_function("{f}({c}, u8)"), id="a-list-after-it"),
        pytest.param(_of_every_function("{f}(u8, {c})"), id="a-list-before-it"),
        pytest.param(_of_every_function("{f}({c}, u8, t)"), id="a-list-and-a-text"),
        pytest.param(_of("arrow_cast({c}, '{w}')", _TYPES), id="casts"),
        pytest.param(_of("concat(arrow_cast({c}, '{w}'), 'a')", _TYPES), id="casts-as-text"),
        pytest.param(_of("{w}({c}, ', ', 'null')", _JOINS), id="joined-items"),
        pytest.param(_of("array_to_string(arrow_cast({c}, '{w}'), '-')", _TYPES), id="joined-casts"),
        pytest.param(_of("array_to_string(array_scale({c}, {w}), '')", ["2", "1e300"]), id="joined-scaled-items"),
        pytest.param(_of("{w}({c}, arrow_cast({c}, 'List(Decimal256(76, 0))'))", _LISTS), id="wider-lists"),
        pytest.param(_of("{w}({c}, d256[1])", _LISTS), id="a-wider-item"),
        pytest.param(_of("{w}({c}, {c}, words)", _LISTS), id="a-list-of-texts"),
        pytest.param(_of("{w}(" + "null, " * 40 + "{c})", _LISTS), id="nulls-beside-a-fixed-size"),
        pytest.param(_of("concat({c}, {w})", ["id", "day", "'a'", "u8"]), id="as-text"),
        pytest.param(_of("{w}(st_geomfromtext({c}))", ["st_astext", "st_dump", "st_asbinary", "st_convexhull"]), id="geometry"),
        pytest.param(_of("string_to_array(arrow_cast({c}, '{w}'), null)", ["Utf8", "Utf8View"]), id="characters"),
        pytest.param(_of("{w}({c}, 'a', 'bcd', 'g')", ["regexp_replace"]), id="replaced-everywhere"),
    ],
)
def test_no_expression_builds_more_than_its_rule_counts(expressions: Iterator[str], table: lance.LanceDataset) -> None:
    judged, short = 0, []
    for sql in expressions:
        try:
            [counted] = refuse_unbounded_expressions([("columns", sql)])
            [answer] = table.scanner(columns={"built": sql}).to_table().column("built").chunks
        except InvalidInputError, ValueError, OSError:
            continue
        judged += 1
        allowed = counted.own_bytes + sum(copies_at(counted, column, schema=table.schema, column=column) * _width(column) for column in counted.copies)
        if answer.nbytes > allowed:
            short.append(f"{sql} builds {answer.nbytes} bytes, counted as {allowed}")

    assert judged
    assert short == []


def _width(column: str) -> int:
    """The bytes of a column's one row; a boolean of a list counts as one, where Arrow keeps eight in a byte."""
    return _WIDER_ROW[column].nbytes + (_ITEMS if column == "bools" else 0)
