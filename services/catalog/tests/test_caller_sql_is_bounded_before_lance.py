"""A caller's SQL is judged by its text before Lance plans it: Lance has no limit on what an expression nests or builds."""

from typing import cast

import pytest
from lance_namespace import InvalidInputError

from catalog.core.expression_bounds import (
    MAX_CALLER_SQL_NESTING,
    MAX_CALLER_SQL_OPERATORS,
    MAX_COLUMN_COPIES,
    MAX_OWN_BYTES,
    Built,
    refuse_unbounded_expressions,
)


def _read(*expressions: str) -> list[Built]:
    return refuse_unbounded_expressions([("filter", sql) for sql in expressions])


@pytest.mark.parametrize("link", [" + 1", "::bigint", " IS NOT TRUE", " OR v", " || '-- /*'"])
def test_an_expression_holds_operators_up_to_the_limit(link: str) -> None:
    _read("v" + link * MAX_CALLER_SQL_OPERATORS)

    with pytest.raises(InvalidInputError, match=f"filter holds {MAX_CALLER_SQL_OPERATORS + 1} operators and casts"):
        _read("v" + link * (MAX_CALLER_SQL_OPERATORS + 1))


@pytest.mark.parametrize("call", ["cast(", "not (", "abs(lower("])
def test_an_expression_nests_calls_up_to_the_limit(call: str) -> None:
    levels = MAX_CALLER_SQL_NESTING // call.count("(")
    siblings = " AND ".join(["(" * 20 + "v" + ")" * 20] * 20)
    _read(f"{siblings} AND {call * levels}v{')' * MAX_CALLER_SQL_NESTING}")

    with pytest.raises(InvalidInputError, match=r"filter nests calls \d+ deep"):
        _read(call * (levels + 1) + "v" + ")" * (MAX_CALLER_SQL_NESTING + 2))


@pytest.mark.parametrize(
    ("within", "over", "refusal"),
    [
        pytest.param("id IN (" + "1," * 32_767 + "1)", "id IN (" + "1," * 32_768 + "1)", "literals of the request over 32768", id="literals"),
        pytest.param("array_has(['" + "','" * 32_766 + "'], t)", "array_has(['" + "','" * 32_768 + "'], t)", "literals of the request", id="quoted-literals"),
        pytest.param("id" + " " * 262_143, "id" + " " * 262_144, "words, spaces and signs outside quotes over 262144", id="spaces"),
        pytest.param("id = 1", "id = 1" + "0" * 1_048_576, "1048582 characters outside quotes", id="characters"),
        pytest.param(f"concat(t, '{'x' * 65_408}')", f"concat(t, '{'x' * 65_409}')", "65537 bytes", id="own-bytes"),
        pytest.param("repeat(md5(''), 511)", "repeat(md5(''), 1000000000)", "128000000128 bytes", id="own-bytes-multiplied"),
        pytest.param("repeat('', 65408)", "repeat('', 65409)", "65537 bytes", id="nothing-multiplied"),
        pytest.param("struct(" + "t," * 1_023 + "t)", "struct(" + "t," * 1_024 + "t)", "copies 't' 1025 times", id="copies-in-a-call"),
        pytest.param("id = repeat(t, 512) || repeat(t, 512)", "id = repeat(t, 512) || repeat(t, 513)", "copies 't' 1025 times", id="joined-in-a-comparison"),
        pytest.param("[" + "t," * 1_023 + "t]", "[" + "t," * 1_024 + "t]", "copies 't' 1025 times", id="array-literal"),
        pytest.param("array_has(repeat(t, 1024), 'a')", "array_has(repeat(t, 1025), 'a')", "copies 't' 1025 times", id="built-inside"),
        pytest.param("repeat(t, 2)", "repeat(t, 1 + 1)", "plain whole number", id="computed-repeat"),
        pytest.param("lpad(t, 16352)", "rpad(t, 16353, 'x')", "65540 bytes", id="pad"),
        pytest.param("replace(t, 'ab', 'x')", "replace(t, 'a', 'x' || t)", "one quoted text", id="replace-with-a-column"),
        pytest.param(f"replace(t, 'ab', '{'x' * 2_048}')", f"replace(t, 'ab', '{'x' * 2_049}')", "copies 't' 1025 times", id="replace-with-more"),
        pytest.param("replace(t, 'a', '')", f"replace(t, '', '{'x' * 1_024}')", "copies 't' 1025 times", id="replace-of-nothing"),
        pytest.param(
            "regexp_replace(t, '(a)', '" + "$1" * 1_023 + "')", "regexp_replace(t, '(a)', '" + "$1" * 1_024 + "')", "copies 't' 1025", id="backreferences"
        ),
        pytest.param(f"regexp_replace(t, 'a', '{'x' * 1_023}', 'g')", f"regexp_replace(t, 'a', '{'x' * 1_024}', 'g')", "copies 't' 1025", id="everywhere"),
        pytest.param("regexp_match(t, '" + "(a)" * 1_023 + "')", "regexp_match(t, '" + "(a)" * 1_024 + "')", "copies 't' 1025 times", id="match-groups"),
        pytest.param(f"array_to_string(t, '{'x' * 1_023}')", f"array_to_string(t, '{'x' * 500}', '{'x' * 524}')", "copies 't' 1025 times", id="joined-items"),
        pytest.param(f"concat_ws(s, {'t, ' * 1_023}t)", f"concat_ws(s, {', '.join(f'c{n}' for n in range(1_025))})", "copies 's' 1025 times", id="separator"),
        pytest.param("translate(repeat(t, 256), 'a', 'é')", "translate(repeat(t, 257), 'a', 'é')", "copies 't' 1028 times", id="translate"),
        pytest.param("arrow_cast(v, 'FixedSizeBinary(65408)')", "arrow_cast(v, 'FixedSizeBinary(65409)')", "65537 bytes", id="fixed-size-type"),
        pytest.param(
            "arrow_cast(null, 'FixedSizeList(4000, Decimal128(1, 0))')",
            "arrow_cast(null, 'FixedSizeList(4000 x non-null FixedSizeList(4, Float64))')",
            "128128 bytes",
            id="fixed-size-lists",
        ),
        pytest.param(
            'arrow_cast(null, \'Struct("a)": FixedSizeBinary(9), "b": Timestamp(Second, Some("UTC")))\')',
            'arrow_cast(null, \'Struct("a)": Utf8, "b": FixedSizeBinary(100000000))\')',
            "100000265 bytes",
            id="struct-type",
        ),
        pytest.param("arrow_cast(t, 'LargeUtf8')", "arrow_cast(t, 'utf8')", "width is not known, 'utf8'", id="unknown-type"),
        pytest.param("array_slice(items, 1, 3)", "array_repeat(items, 3)", r"calls array_repeat\(\)", id="any-size-function"),
        pytest.param("array_dims(v)", "repeat(arrow_typeof(v), 2)", r"calls arrow_typeof\(\)", id="type-written-out"),
        pytest.param("get_field(s, 'a')", "get_field(s)", "without the name of a field", id="no-field"),
        pytest.param("array_has(tags, 'a')", "items[1:3]", "single ':'", id="colon"),
        pytest.param("substr(t, 1)", "substr(str => t)", "=>", id="named-argument"),
        pytest.param("array_filter(items, x -> x > 1)", "array_transform(items, x -> x)", "->", id="lambda-elsewhere"),
        pytest.param("array_any_match(d, x -> x['l'] = 'a')", "array_any_match(d, x -> x['l'] = t)", "only its own parameter", id="lambda-reads-a-column"),
        pytest.param("any_element(d, 'l = ''a''')", "any_element(d, t)", "one quoted text", id="computed-predicate"),
        pytest.param("any_element(d, 'l > 1')", "any_element(d, 'l" + " + 1" * 129 + "')", "holds 129 operators", id="predicate-operators"),
        pytest.param("any_element(d, 'repeat(l, 896)')", "any_element(d, 'repeat(l, 897)')", "builds 1025 times each element", id="element-growth"),
        pytest.param(f"any_element(d, 'l = ''{'x' * 65_000}''')", f"any_element(d, 'l = ''{'x' * 65_536}''')", "quoted predicates", id="predicate-bytes"),
        pytest.param("arrow_cast(v, 'Utf8')", f"arrow_cast(v, '{'List(' * 103}')", "515 characters", id="type-name"),
        pytest.param("json_extract(j, '$.a')", "json_extract(j, '$**.a')", r"holds \*\*", id="json-path"),
        pytest.param("(" * 64 + "v" + ")" * 64, "(" * 65 + "v" + ")" * 65, "brackets over 64 deep", id="brackets"),
        pytest.param(
            f"t = '){'[' * 128}{' ' * (1 << 20)}{'[' * 128}'",
            f"t = '){'[' * 128}{' ' * (1 << 20)}{'[' * 129}'",
            "brackets over 256 deep",
            id="brackets-in-a-text",
        ),
        pytest.param("a," * 8_192, "a," * 8_192 + "a", "too long", id="tokens"),
        pytest.param("cast(t AS decimal(8, 3))", "struct(t AS a, array_repeat(t, 3))", r"calls array_repeat\(\)", id="after-an-alias"),
    ],
)
def test_an_expression_is_refused_past_its_limit_and_told_why(within: str, over: str, refusal: str) -> None:
    _read(within)

    with pytest.raises(InvalidInputError, match=f"^filter .*(?:{refusal})"):
        _read(over)


def test_the_expressions_of_a_request_are_bounded_together() -> None:
    copied = f"repeat(t, {MAX_COLUMN_COPIES // 4})"
    half = f"concat(id, '{'x' * (MAX_OWN_BYTES // 2 - 128)}')"
    numbers = "id IN (" + "1," * 16_383 + "1)"
    assert _read(half, half)[1] == Built(own_bytes=MAX_OWN_BYTES // 2, copies={"id": 10}, text_copies={"id": 1})
    _read(*[copied] * 4)
    _read(numbers, numbers)
    _read(*["1"] * 4_096)

    with pytest.raises(InvalidInputError, match="brings what the request builds"):
        _read(half, half, "concat(id, 'x')")
    with pytest.raises(InvalidInputError, match="brings the copies of 't' in the request to 1025"):
        _read(*[copied] * 4, "t")
    with pytest.raises(InvalidInputError, match="brings the literals of the request over 32768"):
        _read(numbers, numbers, "null")
    with pytest.raises(InvalidInputError, match="brings the words, spaces and signs"):
        _read("id" + " " * 200_000, "id" + " " * 200_000)
    with pytest.raises(InvalidInputError, match="the request holds 4097 expressions"):
        _read(*["1"] * 4_097)


@pytest.mark.parametrize(
    ("sql", "own_bytes", "copies", "text_copies"),
    [
        pytest.param("t = '" + "x" * 1_048_576 + "'", 8, {"t": 1}, {"t": 1}, id="long-text-compared"),
        pytest.param("id IN (" + ", ".join(["-1"] * 32_768) + ")", 8, {"id": 1}, {"id": 1}, id="long-list"),
        pytest.param("array_has_any(tags, [" + ", ".join(["'ab'"] * 32_768) + "])", 128, {"tags": 1}, {"tags": 1}, id="labels"),
        pytest.param("v = '<2,000 \" or \">'", 8, {"v": 1}, {"v": 1}, id="operators-in-a-text"),
        pytest.param("day >= date '2020-01-01'", 8, {"day": 1}, {"day": 1}, id="typed-literal"),
        pytest.param("meta . `a b`.c IS NULL OR meta['a'] = 1", 8, {"meta.a b.c": 1, "meta": 1}, {"meta.a b.c": 1, "meta": 1}, id="nested-fields"),
        pytest.param("concat(a@b, #x)", 128, {"a@b": 10, "#x": 10}, {"a@b": 1, "#x": 1}, id="names-with-at-and-hash"),
        pytest.param("match = 1 AND t match 'x'", 8, {"match": 1, "t": 1}, {"match": 1, "t": 1}, id="operator-word-as-a-column"),
        pytest.param("coalesce(lower(trim(t)), 'none')", 516, {"t": 2}, {"t": 2}, id="calls"),
        pytest.param("coalesce(a, b)", 192, {"a": 32, "b": 32}, {"a": 1, "b": 1}, id="either-column"),
        pytest.param("regexp_replace(t, '[0-9]+', '[REDACTED EMAIL]', 'g')", 144, {"t": 170}, {"t": 17}, id="redaction"),
        pytest.param("replace(replace(t, '&', '&amp;'), '<', '&lt;')", 640, {"t": 20}, {"t": 20}, id="escaping"),
        pytest.param("id::varchar || '-' || t", 513, {"id": 1, "t": 1}, {"id": 1, "t": 1}, id="joined-texts"),
        pytest.param("cast(v AS text)", 256, {"v": 1}, {"v": 1}, id="cast"),
        pytest.param("array_to_string(array_scale(v, 2), ',')", 5_840, {"v": 336}, {"v": 336}, id="joined-scaled-numbers"),
        pytest.param("json_get_string(note, 'email')", 133, {"note": 1}, {"note": 1}, id="json"),
        pytest.param("any_element(d, 'l = ''a''')", 128, {"d": 9}, {"d": 9}, id="elements"),
        pytest.param("array_has(v, 5)", 128, {"v": 32}, {"v": 1}, id="number-in-a-list"),
        pytest.param(None, 0, {}, {}, id="absent"),
    ],
)
def test_an_everyday_expression_is_accepted_and_answers_what_it_builds(
    sql: str | None, own_bytes: int, copies: dict[str, int], text_copies: dict[str, int]
) -> None:
    assert refuse_unbounded_expressions([("filter", sql)]) == [Built(own_bytes=own_bytes, copies=copies, text_copies=text_copies)]


@pytest.mark.parametrize("sql", ["v = 1 -- '\n + 1", "v = 1 /* ' */ + 1", "v = $$'$$ + 1"])
def test_a_comment_or_a_dollar_quoted_text_is_refused(sql: str) -> None:
    with pytest.raises(InvalidInputError, match=r"filter holds a comment or a \$ outside quotes"):
        _read(sql)


def test_an_expression_that_is_no_string_is_a_type_error() -> None:
    with pytest.raises(TypeError, match="filter must be a SQL string, got int"):
        refuse_unbounded_expressions([("filter", cast("str", 1))])
